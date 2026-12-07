#!/usr/bin/env python3
import argparse
import asyncio
import base64
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import time
import unicodedata
import urllib.request

from agents import AGENTS, AgentError


ROOT = Path(os.getenv("TELEGRAM_HOOK_DIR", Path.home() / ".config/telegram-hook"))
SOCKET = ROOT / "control.sock"
PREVIEW_LIMIT = 2700
IDLE_UNLOCK_SECONDS = 30 * 60
MAX_UNLOCK_SECONDS = 4 * 60 * 60
COMMAND_ALIASES = {
    "/abbina": "/pair",
    "/sessioni": "/sessions",
    "/nuovo": "/new",
    "/sblocca": "/unlock",
    "/blocca": "/lock",
    "/ultimo": "/last",
    "/ferma": "/stop",
    "/permessi": "/permissions",
    "/piano": "/plan",
    "/esegui": "/execute",
    "/compito": "/task",
    "/rispondi": "/answer",
    "/esci": "/exit",
    "/sì": "/yes",
}
MODE_ALIASES = {"prudente": "cautious", "lettura": "read"}
LEGACY_EVENT_KINDS = {
    "agente": "agent", "utente": "user", "stato": "status", "errore": "error",
    "piano": "plan", "approvazione": "approval", "domanda": "question",
}


def token_file(settings):
    if "token_file" in settings:
        return ROOT / settings["token_file"]
    legacy = list(ROOT.glob("*_bot-token"))
    default = ROOT / "bot-token"
    if not default.exists() and len(legacy) == 1:
        return legacy[0]
    return default


@dataclass
class Control:
    unlock_until: float = 0
    idle_unlock_until: float = 0
    failed_until: float = 0
    selected: str | None = None
    project_choices: dict = field(default_factory=dict)
    new_choices: dict = field(default_factory=dict)


def visible(text):
    return "".join(char if char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf"}
                   else f"\\u{ord(char):04x}" for char in text)


def store(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)


def totp(secret, counter):
    key = base64.b32decode(secret)
    digest = hmac.digest(key, counter.to_bytes(8, "big"), hashlib.sha1)
    offset = digest[-1] & 15
    return f"{(int.from_bytes(digest[offset:offset + 4], 'big') & 0x7fffffff) % 1000000:06d}"


def telegram(token, method, data):
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        json.dumps(data).encode(), {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=40) as response:
        payload = json.load(response)
    if not payload.get("ok"):
        raise RuntimeError("Telegram rejected the request")
    return payload["result"]


class Service:
    def __init__(self, token):
        self.api_token = token
        self.settings = json.loads((ROOT / "settings.json").read_text())
        self.path = ROOT / "state.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {}
        bot_id = self.settings.get("bot_id")
        if bot_id and self.state.get("bot_id") != bot_id and self.settings.get("binding"):
            self.state.pop("offset", None)
            self.state.update(self.settings["binding"], bot_id=bot_id)
            self.save()
        self.sessions = self.state.setdefault("sessions", {})
        for session in self.sessions.values():
            if "approval_mode" in session:
                mode = session["approval_mode"]
                session["approval_mode"] = MODE_ALIASES.get(mode, mode)
            for event in session["events"]:
                event["kind"] = LEGACY_EVENT_KINDS.get(event["kind"], event["kind"])
        self.tasks = {}
        self.planning = set()
        self.queued = {}
        self.pending = {}
        self.outbox = asyncio.Queue()
        self.pairing = None
        self.controls = {}
        self.username = self.settings.get("bot_username")

    @property
    def enabled_agents(self):
        return [name for name in AGENTS if name in self.settings.get("agents", AGENTS)]

    @property
    def chat_id(self):
        return self.state.get("chat_id", self.state.get("owner"))

    def control(self, sender):
        return self.controls.setdefault(sender, Control())

    def save(self):
        store(self.path, self.state)

    def is_unlocked(self, now, control):
        return now < control.unlock_until and (bool(self.tasks) or now < control.idle_unlock_until)

    def unlock(self, now, control):
        control.unlock_until = now + MAX_UNLOCK_SECONDS
        control.idle_unlock_until = now + IDLE_UNLOCK_SECONDS

    def emit(self, sid, kind, message, keyboard=None):
        message = visible(message)
        session = self.sessions[sid]
        events = session["events"]
        event = {"n": events[-1]["n"] + 1 if events else 1,
                 "kind": kind, "text": message}
        events.append(event)
        del events[:-200]
        self.save()
        owner = self.chat_id
        if owner and self.api_token:
            data = {"chat_id": owner, "text": f"{session['project']} · {session['agent']} · {sid}\n"
                    + message[:3500]}
            if keyboard:
                data["reply_markup"] = {"inline_keyboard": [keyboard]}
            self.outbox.put_nowait(("sendMessage", data))

    def listing(self):
        return [{"id": sid, "project": session["project"], "agent": session["agent"],
                 "status": ("waiting for input" if any(p["sid"] == sid for p in self.pending.values())
                            else "running" if sid in self.tasks else "idle")}
                for sid, session in self.sessions.items()]

    def new(self, project, agent):
        if project not in self.settings["projects"] or agent not in self.enabled_agents:
            raise ValueError("Unknown project or agent.")
        if not Path(self.settings["projects"][project]).is_dir():
            raise ValueError("The project directory does not exist.")
        sid = secrets.token_hex(4)
        self.sessions[sid] = {"project": project, "agent": agent, "remote_id": None, "events": []}
        self.save()
        return sid

    async def ask(self, sid, kind, details, *, allow=False, questions=None):
        rid = secrets.token_hex(5)
        future = asyncio.get_running_loop().create_future()
        keyboard = None
        if kind == "approval":
            # An approval must display the entire action in the approval message.
            details = visible(details)
            allow = allow and bool(details) and len(details) <= PREVIEW_LIMIT
            message = f"Request {rid}\n{details}"
            if not allow:
                message = f"Request {rid}: incomplete preview.\n{details[:PREVIEW_LIMIT]}"
            keyboard = [{"text": "Deny", "callback_data": f"no:{rid}"}]
            if allow:
                keyboard.insert(0, {"text": "Allow once", "callback_data": f"yes:{rid}"})
        else:
            questions = questions or []
            lines = []
            for index, question in enumerate(questions, 1):
                options = "\n".join(f"• {o['label']}" for o in question.get("options", []))
                lines.append(f"{index}. {question['question']}\n{options}")
            message = f"Question {rid}\n" + "\n".join(lines)
            message += f"\nUse /answer {rid} followed by your answers separated by |."
            if not questions or len(message) > PREVIEW_LIMIT:
                return None
        self.pending[rid] = {"sid": sid, "kind": kind, "allow": allow,
                             "count": len(questions or []), "future": future}
        try:
            self.emit(sid, kind, message, keyboard)
            try:
                return await asyncio.wait_for(future, 180)
            except TimeoutError:
                return None
        finally:
            self.pending.pop(rid, None)
            self.emit(sid, "status", f"Request {rid} closed.")

    def answer(self, rid, value):
        request = self.pending.get(rid)
        if not request or request["future"].done():
            raise ValueError("Request already closed or expired.")
        if request["kind"] == "approval":
            valid = value is False or (value is True and request["allow"])
        else:
            valid = isinstance(value, list) and len(value) == request["count"] and all(value)
        if not valid:
            raise ValueError("Invalid response for this request.")
        request["future"].set_result(value)
        return "Response recorded."

    def approval_mode(self, sid, mode=None):
        session = self.sessions.get(sid)
        if not session:
            raise ValueError("Unknown session.")
        if mode is not None:
            mode = MODE_ALIASES.get(mode, mode)
            if mode not in {"cautious", "read"}:
                raise ValueError("Choose cautious or read.")
            if mode == "read" and session["agent"] != "claude":
                raise ValueError("Read mode is available for Claude Code.")
            session["approval_mode"] = mode
            self.save()
        return f"Permissions for {session['project']} · {sid}: {session.get('approval_mode', 'cautious')}."

    def submit(self, sid, prompt, source, *, purpose=None):
        if sid not in self.sessions or not prompt.strip() or len(prompt) > 16000:
            raise ValueError("Invalid session or message.")
        if self.sessions[sid]["agent"] not in self.enabled_agents:
            raise ValueError("This session’s agent is disabled.")
        if sid in self.tasks:
            if purpose or sid in self.planning:
                raise ValueError("Wait for the current turn to finish.")
            if sid in self.queued:
                raise ValueError("This session already has a queued task.")
            self.queued[sid] = (prompt, source)
            return "Task queued for the next turn."
        if self.sessions[sid].pop("plan", None) is not None:
            self.save()
        if purpose == "plan":
            self.planning.add(sid)
        if not self.tasks:
            now = time.monotonic()
            for control in self.controls.values():
                if not self.is_unlocked(now, control):
                    control.unlock_until = 0
        task = asyncio.create_task(self.run_turn(sid, prompt, source, purpose))
        self.tasks[sid] = task
        task.add_done_callback(lambda finished: self.turn_finished(sid, finished))
        return "Task submitted."

    def request_plan(self, sid, task, source):
        if self.sessions[sid]["agent"] != "claude":
            raise ValueError("Plan approval is available for Claude Code.")
        if not task.strip() or len(task) > 4000:
            raise ValueError("Describe the task after /plan.")
        prompt = (
            "Prepare a plan only. Inspect the project in read-only mode. "
            "Write one final plan in the language of the task, within 2,000 characters, covering the files, "
            "steps, checks, and any sensitive actions required. "
            "End the turn after presenting the plan.\n\nTask: " + task
        )
        return self.submit(sid, prompt, source, purpose="plan")

    def approve_plan(self, sid, plan_id, source):
        plan = self.sessions.get(sid, {}).get("plan")
        if not plan or plan["id"] != plan_id:
            raise ValueError("The plan was already approved or replaced by another task.")
        prompt = (
            "Execute the approved plan below. Stay within its scope. "
            "If you need to change scope or take a risky action, stop and ask. "
            "Report what you changed and verified.\n\n" + plan["text"]
        )
        return self.submit(sid, prompt, source, purpose="execute")

    def turn_finished(self, sid, task):
        self.tasks.pop(sid, None)
        self.planning.discard(sid)
        if not self.tasks:
            deadline = time.monotonic() + IDLE_UNLOCK_SECONDS
            for control in self.controls.values():
                control.idle_unlock_until = deadline
        next_turn = self.queued.pop(sid, None)
        if next_turn and not task.cancelled() and task.exception() is None and task.result():
            self.submit(sid, *next_turn)
        elif next_turn:
            self.emit(sid, "status", "Queued task discarded after cancellation or failure.")

    async def run_turn(self, sid, prompt, source, purpose=None):
        session = self.sessions[sid]
        plan_output = []

        def save_id(remote_id):
            if session["remote_id"] != remote_id:
                session["remote_id"] = remote_id
                self.save()

        def publish(kind, message):
            if purpose == "plan" and kind == "agent":
                plan_output.append(message)
            elif message:
                self.emit(sid, kind, message)

        async def ask(*args, read_only=False, routine_edit=False, **kwargs):
            if purpose == "plan":
                return read_only or None
            if read_only and (purpose == "execute" or session.get("approval_mode") == "read"):
                return True
            if routine_edit and purpose == "execute":
                return True
            return await self.ask(sid, *args, **kwargs)

        try:
            publish("user", f"{source}: {prompt}")
            options = {"planning": True} if purpose == "plan" else {}
            binary = self.settings.get("agent_paths", {}).get(session["agent"])
            if binary:
                options["binary"] = binary
            await AGENTS[session["agent"]](self.settings["projects"][session["project"]],
                                          session["remote_id"], prompt, save_id, publish, ask, **options)
            if purpose == "plan":
                plan = visible("\n\n".join(plan_output)).strip()
                if not plan or len(plan) > PREVIEW_LIMIT:
                    publish("status", "No plan was returned, or it was too long to approve. Ask for a shorter plan.")
                    return False
                plan_id = secrets.token_hex(4)
                session["plan"] = {"text": plan, "id": plan_id}
                self.emit(sid, "plan", f"{plan}\n\nTo start: /execute {plan_id}", [
                    {"text": "Approve plan", "callback_data": f"plan:{sid}:{plan_id}"},
                ])
            publish("status", "Turn completed.")
            return True
        except asyncio.CancelledError:
            publish("status", "Turn interrupted.")
            raise
        except AgentError as error:
            publish("error", str(error))
        except Exception as error:
            publish("error", f"Agent communication error ({type(error).__name__}).")

    def local(self, args):
        action, *rest = args
        if action == "pair" and (rest or not self.state.get("owner")):
            kind = rest[0] if rest else "private"
            if kind not in {"private", "group"}:
                raise ValueError("Choose private or group.")
            if kind == "group" and not self.state.get("owner"):
                raise ValueError("Pair the owner's private chat first.")
            code = secrets.token_hex(8)
            self.pairing = (code, time.monotonic() + 300, kind)
            return f"/pair {code}"
        if action == "admin-status":
            return {"chat_id": self.chat_id, "owner": self.state.get("owner"),
                    "members": sorted(map(int, self.state.get("members", {}))),
                    "agents": self.enabled_agents, "projects": self.settings["projects"],
                    "bot": self.username}
        if action == "member-add":
            uid = int(rest[0])
            if uid <= 0 or uid == self.state.get("owner"):
                raise ValueError("Enter another user's numeric Telegram ID.")
            secret = base64.b32encode(secrets.token_bytes(20)).decode()
            self.state.setdefault("members", {})[str(uid)] = {"totp": secret}
            self.controls.pop(uid, None)
            self.save()
            return secret
        if action == "member-remove":
            uid = int(rest[0])
            if self.state.get("members", {}).pop(str(uid), None) is None:
                raise ValueError("User not found.")
            self.controls.pop(uid, None)
            self.save()
            return "User removed."
        if action == "configure-agent":
            name, binary = rest
            if name not in AGENTS or not Path(binary).is_file():
                raise ValueError("Invalid agent or executable path.")
            self.settings["agents"] = list(dict.fromkeys([*self.enabled_agents, name]))
            self.settings.setdefault("agent_paths", {})[name] = binary
            store(ROOT / "settings.json", self.settings)
            return f"Agent {name} enabled."
        if action == "project-add":
            name, folder = rest
            path = Path(folder).expanduser().resolve(strict=True)
            if not name or len(name) > 48 or not path.is_dir() or name in self.settings["projects"]:
                raise ValueError("Duplicate name or invalid directory.")
            self.settings["projects"][name] = str(path)
            store(ROOT / "settings.json", self.settings)
            return f"Project {name} enabled."
        if action == "list":
            return self.listing()
        if action == "new":
            return self.new(*rest)
        if action == "send":
            return self.submit(*rest, source="VS Code")
        if action == "events":
            sid, after = rest
            return [event for event in self.sessions[sid]["events"] if event["n"] > int(after)]
        if action == "answer":
            return self.answer(*rest)
        if action == "permissions":
            return self.approval_mode(*rest)
        if action == "plan":
            return self.request_plan(*rest, source="VS Code")
        if action == "execute":
            return self.approve_plan(*rest, source="VS Code")
        if action == "stop" and rest[0] in self.tasks:
            self.tasks[rest[0]].cancel()
            return "Cancellation requested."
        raise ValueError("Operation unavailable.")

    async def handle_local(self, reader, writer):
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 10))
            result = {"result": self.local(request)}
        except (ValueError, KeyError, TypeError, IndexError, TimeoutError) as error:
            result = {"error": str(error)}
        try:
            writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()

    def notify(self, owner, text, rows=None):
        data = {"chat_id": owner, "text": text}
        if rows:
            data["reply_markup"] = {"inline_keyboard": rows}
        self.outbox.put_nowait(("sendMessage", data))

    def show_menu(self, owner):
        self.notify(owner, "Telegram Hook", [
            [{"text": "New session", "callback_data": "menu:new"},
             {"text": "Sessions", "callback_data": "menu:sessions"}],
            [{"text": "Unlock", "callback_data": "menu:unlock"},
             {"text": "Lock", "callback_data": "menu:lock"}],
        ])

    def show_sessions(self, owner):
        sessions = self.listing()[-20:]
        rows = [[{"text": f"{s['project']} · {s['agent']} · {s['id']}",
                  "callback_data": f"select:{s['id']}"}] for s in sessions]
        status = "\n".join(f"{s['id']} · {s['status']}" for s in sessions)
        self.notify(owner, status or "No sessions. Use /new to create one.", rows)

    def show_projects(self, owner, control):
        control.new_choices.clear()
        control.project_choices = {secrets.token_hex(5): project
                                for project in sorted(self.settings["projects"], key=str.casefold)}
        buttons = [{"text": project, "callback_data": f"project:{key}"}
                   for key, project in control.project_choices.items()]
        rows = [buttons[index:index + 2] for index in range(0, len(buttons), 2)]
        self.notify(owner, "Choose a project.", rows)

    def show_agents(self, owner, project, control):
        control.new_choices = {secrets.token_hex(5): (project, agent) for agent in self.enabled_agents}
        buttons = [{"text": "Codex" if agent == "codex" else "Claude Code",
                    "callback_data": f"new:{key}"} for key, (_, agent) in control.new_choices.items()]
        self.notify(owner, f"{project}\nChoose an agent.", [buttons])

    async def telegram_update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = (callback or message).get("from", {}).get("id")
        chat = message.get("chat", {})
        chat_id, chat_type = chat.get("id"), chat.get("type")
        private = chat_type == "private" and sender == chat_id
        group = chat_type in {"group", "supergroup"}
        if not isinstance(sender, int) or sender <= 0 or not (private or group):
            return
        primary = self.state.get("owner")
        member = self.state.get("members", {}).get(str(sender))
        text = message.get("text", "").strip()
        action, _, value = text.partition(" ")
        if action.startswith("/") and "@" in action:
            action, _, username = action.partition("@")
            if not self.username or username.casefold() != self.username.casefold():
                return
        action = COMMAND_ALIASES.get(action, action)
        if not callback and private and action == "/id":
            self.notify(sender, f"Your Telegram ID: {sender}")
            return
        if (not callback and action == "/pair" and self.pairing and primary in (None, sender)
                and time.monotonic() < self.pairing[1]
                and self.pairing[2] == ("private" if private else "group")
                and hmac.compare_digest(value.encode(), self.pairing[0].encode())):
            self.state.update(owner=sender, chat_id=chat_id)
            self.controls.clear()
            self.pairing = None
            self.save()
            self.notify(chat_id, "Chat paired.")
            self.show_menu(chat_id)
            return
        if sender != primary and member is None:
            return
        if chat_id != self.chat_id:
            if not private or callback or action not in {"/start", "/unlock", "/lock"}:
                return
            if action == "/start":
                self.notify(sender, "Send /unlock followed by your authenticator code.")
                return
        if group and not callback and not action.startswith("/"):
            return
        owner = chat_id
        control = self.control(sender)
        now = time.monotonic()
        unlocked = self.is_unlocked(now, control)
        if callback:
            try:
                verb, _, identifier = callback.get("data", "").partition(":")
                if verb == "menu":
                    reply = ""
                    if identifier == "sessions":
                        self.show_sessions(owner)
                    elif identifier == "new" and unlocked:
                        self.show_projects(owner, control)
                    elif identifier in {"unlock", "new"}:
                        self.unlock_hint(owner, group)
                    elif identifier == "lock":
                        control.unlock_until = 0
                        reply = "Controls locked."
                elif verb == "select" and identifier in self.sessions:
                    control.selected = identifier
                    reply = f"Session {identifier} selected."
                elif not unlocked:
                    reply = "Use /unlock before continuing."
                elif verb in ("yes", "no"):
                    reply = self.answer(identifier, verb == "yes")
                    self.outbox.put_nowait(("editMessageReplyMarkup", {
                        "chat_id": owner, "message_id": message["message_id"],
                        "reply_markup": {"inline_keyboard": []},
                    }))
                elif verb == "project" and identifier in control.project_choices:
                    self.show_agents(owner, control.project_choices[identifier], control)
                    reply = ""
                elif verb == "permissions":
                    sid, _, mode = identifier.partition(":")
                    reply = self.approval_mode(sid, mode)
                    self.notify(owner, reply)
                elif verb == "plan":
                    sid, _, plan_id = identifier.partition(":")
                    reply = self.approve_plan(sid, plan_id, "Telegram")
                elif verb == "new" and identifier in control.new_choices:
                    control.selected = self.new(*control.new_choices[identifier])
                    project, agent = control.new_choices[identifier]
                    control.new_choices.clear()
                    hint = "Use /task followed by your request." if group else "Send your first task."
                    reply = f"{project} · {agent} · {control.selected}\n{hint}"
                    rows = [[{"text": "Open this session",
                              "callback_data": f"select:{control.selected}"}]] if group else None
                    self.notify(owner, reply, rows)
                else:
                    reply = "Button expired."
            except ValueError as error:
                reply = str(error)
            self.outbox.put_nowait(("answerCallbackQuery", {"callback_query_id": callback["id"],
                                                            "text": reply[:180]}))
            return
        if action == "/unlock":
            if group:
                if value:
                    self.outbox.put_nowait(("deleteMessage", {"chat_id": owner,
                                                             "message_id": message["message_id"]}))
                self.unlock_hint(owner, group)
                return
            if not value:
                reply = "Use /unlock followed by your six-digit authenticator code."
            elif now < control.failed_until:
                reply = "Wait before trying again."
            else:
                counter = int(time.time()) // 30
                auth = self.state if sender == primary else member
                secret = self.settings["totp"] if sender == primary else member["totp"]
                last = auth.get("totp_counter", -1)
                matched = next((i for i in (counter, counter - 1, counter + 1)
                                if i > last and hmac.compare_digest(value.encode(),
                                                                   totp(secret, i).encode())), None)
                if matched is None:
                    control.failed_until = now + 15
                    reply = "Invalid or previously used code."
                else:
                    auth["totp_counter"] = matched
                    self.save()
                    self.unlock(now, control)
                    reply = ("Controls unlocked. 30 minutes while idle, "
                             "up to 4 hours with an active turn. Use /lock to lock immediately.")
            if value:
                self.outbox.put_nowait(("deleteMessage", {"chat_id": owner,
                                                         "message_id": message["message_id"]}))
        elif action == "/lock":
            control.unlock_until = 0
            reply = "Controls locked."
        elif action == "/sessions":
            self.show_sessions(owner)
            return
        elif action in ("/start", "/menu"):
            self.show_menu(owner)
            return
        elif action == "/help":
            reply = "/sessions · /new · /unlock · /lock · /last · /stop · /permissions · /plan · /task"
        elif not unlocked:
            if group:
                self.unlock_hint(owner, group)
                return
            reply = "Use /unlock before controlling the agent."
        elif action == "/new":
            self.show_projects(owner, control)
            return
        else:
            try:
                if action == "/answer":
                    rid, _, answers = value.partition(" ")
                    reply = self.answer(rid, [a.strip() for a in answers.split("|")])
                elif not control.selected:
                    reply = "Select a session with /sessions."
                elif action == "/permissions":
                    if value:
                        reply = self.approval_mode(control.selected, value)
                    else:
                        sid = control.selected
                        rows = [[{"text": mode.capitalize(), "callback_data": f"permissions:{sid}:{mode}"}
                                 for mode in ("cautious", "read")]]
                        self.notify(owner, self.approval_mode(sid), rows)
                        return
                elif action == "/plan":
                    reply = self.request_plan(control.selected, value, f"Telegram · {sender}")
                elif action == "/execute":
                    reply = self.approve_plan(control.selected, value, f"Telegram · {sender}")
                elif action == "/last":
                    events = self.sessions[control.selected]["events"]
                    reply = next((e["text"] for e in reversed(events) if e["kind"] == "agent"),
                                 "No response recorded.")[:3500]
                elif action == "/stop":
                    reply = self.local(["stop", control.selected])
                elif action == "/task":
                    reply = self.submit(control.selected, value, source=f"Telegram · {sender}" if group else "Telegram")
                elif action.startswith("/"):
                    reply = "Unknown command. Use /help."
                else:
                    reply = self.submit(control.selected, text, source="Telegram")
            except ValueError as error:
                reply = str(error)
        self.notify(owner, reply)
        if action == "/unlock" and self.is_unlocked(now, control) and not unlocked:
            if owner == self.chat_id:
                self.show_menu(owner)
            else:
                self.notify(owner, "Return to the group and use /menu.")

    def unlock_hint(self, chat_id, group):
        rows = None
        if group and self.username:
            rows = [[{"text": "Open private chat", "url": f"https://t.me/{self.username}?start=unlock"}]]
        self.notify(chat_id, "Send /unlock and your authenticator code in the bot’s private chat.", rows)

    async def poll(self):
        while True:
            try:
                if not self.username:
                    identity = await asyncio.to_thread(telegram, self.api_token, "getMe", {})
                    self.username = identity["username"]
                updates = await asyncio.to_thread(
                    telegram, self.api_token, "getUpdates", {
                        "offset": self.state.get("offset", 0), "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    })
                for update in updates:
                    await self.telegram_update(update)
                    self.state["offset"] = update["update_id"] + 1
                    self.save()
            except Exception:
                print("Could not receive Telegram updates. Retrying in 5 seconds.", flush=True)
                await asyncio.sleep(5)

    async def deliver(self):
        while True:
            method, data = await self.outbox.get()
            try:
                await asyncio.to_thread(telegram, self.api_token, method, data)
            except Exception:
                print(f"Telegram: {method} failed.", flush=True)


async def serve(offline):
    if ROOT.stat().st_mode & 0o077:
        raise SystemExit(f"Set directory permissions to 700: chmod 700 '{ROOT}'")
    with (ROOT / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Service already running.")
        token = None
        if not offline:
            settings = json.loads((ROOT / "settings.json").read_text())
            token_path = token_file(settings)
            if token_path.stat().st_mode & 0o077:
                raise SystemExit(f"Set token permissions to 600: chmod 600 '{token_path}'")
            token = token_path.read_text().strip()
        service = Service(token)
        SOCKET.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(service.handle_local, path=SOCKET)
        try:
            async with server, asyncio.TaskGroup() as group:
                group.create_task(server.serve_forever())
                if token:
                    group.create_task(service.poll())
                    group.create_task(service.deliver())
        finally:
            turns = list(service.tasks.values())
            for task in turns:
                task.cancel()
            await asyncio.gather(*turns, return_exceptions=True)
            SOCKET.unlink(missing_ok=True)


async def local_call(*args):
    reader, writer = await asyncio.open_unix_connection(SOCKET, limit=8 * 1024 * 1024)
    try:
        writer.write(json.dumps(args).encode() + b"\n")
        await writer.drain()
        response = json.loads(await reader.readline())
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]
    finally:
        writer.close()
        await writer.wait_closed()


async def watch(sid):
    after = 0
    while True:
        for event in await local_call("events", sid, after):
            print(f"[{event['kind']}] {event['text']}", flush=True)
            after = event["n"]
        await asyncio.sleep(1)


def current_project(cwd, projects):
    matches = [(len(path.parts), name) for name, folder in projects.items()
               if cwd.is_relative_to(path := Path(folder).resolve())]
    return max(matches)[1] if matches else None


async def open_session(target):
    sessions = await local_call("list")
    if target is None:
        settings = json.loads((ROOT / "settings.json").read_text())
        target = current_project(Path.cwd().resolve(), settings["projects"])
    matches = [session for session in sessions if session["id"] == target]
    if not matches:
        matches = [session for session in sessions if target is None or session["project"] == target]
    if not matches:
        raise ValueError(f"No session for {target}." if target else "No sessions available.")
    if len(matches) == 1:
        session = matches[0]
    else:
        for index, option in enumerate(matches, 1):
            print(f"{index}. {option['project']} · {option['agent']} · {option['status']}")
        choice = await asyncio.to_thread(input, "Choose a session: ")
        if not choice.isdecimal() or not 1 <= int(choice) <= len(matches):
            raise ValueError("Choose a number from the list.")
        session = matches[int(choice) - 1]
    print(f"{session['project']} · {session['agent']} · {session['status']}")
    await attach(session["id"])


async def attach(sid):
    print(f"Session {sid}. Send a task or type /help for commands.")
    watcher = asyncio.create_task(watch(sid))
    try:
        while True:
            line = (await asyncio.to_thread(input)).strip()
            if not line:
                continue
            command, _, value = line.partition(" ")
            command = COMMAND_ALIASES.get(command, command)
            try:
                if command == "/help":
                    print("/yes ID · /no ID · /answer ID answer | answer · /permissions [cautious|read] · /plan task · /execute ID · /stop · /exit")
                elif command == "/exit":
                    return
                elif command == "/stop":
                    print(await local_call("stop", sid))
                elif command == "/permissions":
                    print(await local_call("permissions", sid, value or None))
                elif command == "/plan":
                    print(await local_call("plan", sid, value))
                elif command == "/execute":
                    print(await local_call("execute", sid, value))
                elif command in ("/yes", "/no"):
                    print(await local_call("answer", value, command == "/yes"))
                elif command == "/answer":
                    rid, _, answers = value.partition(" ")
                    print(await local_call("answer", rid, [a.strip() for a in answers.split("|")]))
                else:
                    print(await local_call("send", sid, line))
            except ValueError as error:
                print(error)
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher


def main():
    parser = argparse.ArgumentParser(description="Control Codex and Claude Code from a terminal or Telegram")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup")
    commands.add_parser("serve").add_argument("--offline", action="store_true")
    commands.add_parser("pair")
    commands.add_parser("list")
    new = commands.add_parser("new")
    new.add_argument("project")
    new.add_argument("agent", choices=AGENTS)
    commands.add_parser("attach").add_argument("session", nargs="?")
    commands.add_parser("admin").add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.command == "setup":
            ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = ROOT / "settings.json"
            with path.open("x") as file:
                secret = base64.b32encode(secrets.token_bytes(20)).decode()
                json.dump({"projects": {}, "totp": secret}, file)
            print(f"Telegram Hook authenticator key (TOTP, 6 digits, 30 seconds): {secret}")
        elif args.command == "serve":
            asyncio.run(serve(args.offline))
        elif args.command == "attach":
            asyncio.run(open_session(args.session))
        elif args.command == "admin":
            from admin import main as admin_main
            admin_main(args.arguments)
        else:
            params = [args.project, args.agent] if args.command == "new" else []
            result = asyncio.run(local_call(args.command, *params))
            print(json.dumps(result, ensure_ascii=False, indent=2) if isinstance(result, list) else result)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except (KeyboardInterrupt, EOFError):
        pass


if __name__ == "__main__":
    main()
