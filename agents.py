import asyncio
import json
import os
from pathlib import Path
import re
import shutil


class AgentError(Exception):
    pass


READ_SHELL = {
    "pwd": set(), "ls": {"-a", "-l", "-la", "-al", "-h", "-lh", "-lah", "-alh"},
    "cat": {"-n"}, "head": set(), "tail": set(), "wc": {"-l", "-w", "-c"},
}


def project_read(cwd, name, inputs):
    root = Path(cwd).resolve()

    def inside(value):
        if not isinstance(value, str) or not value:
            return False
        try:
            return (root / value).resolve().is_relative_to(root)
        except (OSError, RuntimeError, ValueError):
            return False

    if name == "Read":
        return inside(inputs.get("file_path"))
    if name in {"Glob", "Grep"}:
        if "path" in inputs and not inside(inputs["path"]):
            return False
        pattern = inputs.get("pattern")
        return isinstance(pattern, str) and (name == "Grep" or not Path(pattern).is_absolute()
                                             and ".." not in Path(pattern).parts)
    if name != "Bash" or inputs.get("dangerouslyDisableSandbox"):
        return False
    command = inputs.get("command", "")
    if not isinstance(command, str) or not re.fullmatch(r"[A-Za-z0-9_./ -]+", command):
        return False
    words = command.split()
    if not words or words[0] not in READ_SHELL:
        return False
    executable, *args = words
    if executable == "pwd":
        return not args
    return all(arg in READ_SHELL[executable] if arg.startswith("-") else inside(arg)
               for arg in args) and (executable == "ls" or any(not a.startswith("-") for a in args))


def project_edit(cwd, name, inputs):
    if name not in {"Edit", "Write", "MultiEdit"}:
        return False
    value = inputs.get("file_path")
    if not isinstance(value, str) or not value:
        return False
    root = Path(cwd).resolve()
    candidate = root / value
    try:
        lexical = candidate.relative_to(root)
        resolved = candidate.resolve().relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    for path in (lexical, resolved):
        if not path.parts or any(part.startswith(".") or part.casefold() in {
            "deploy", "deployment", "infra", "k8s", "kubernetes", "migrations", "secrets",
        } for part in path.parts):
            return False
        filename = path.name.casefold()
        if (filename.startswith(("dockerfile", "compose", "deploy", "makefile"))
                or filename in {"package.json", "package-lock.json", "pyproject.toml",
                                 "gemfile", "cargo.toml", "go.mod", "go.sum", "uv.lock",
                                 "pnpm-lock.yaml", "yarn.lock"}
                or filename.startswith("requirements")
                or path.suffix.casefold() in {".pem", ".key", ".sh", ".tf", ".sql", ".yaml", ".yml"}):
            return False
        if path.suffix.casefold() not in {
            ".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".html",
            ".vue", ".svelte", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".md",
        }:
            return False
    return True


class JsonProcess:
    def __init__(self, process):
        self.process = process

    @classmethod
    async def start(cls, command, cwd):
        binary = shutil.which(command[0])
        if not binary:
            raise AgentError(f"Executable not found: {command[0]}")
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        process = await asyncio.create_subprocess_exec(
            binary, *command[1:], cwd=cwd, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=8 * 1024 * 1024,
            start_new_session=True,
        )
        return cls(process)

    async def send(self, payload):
        self.process.stdin.write(json.dumps(payload).encode() + b"\n")
        await self.process.stdin.drain()

    async def receive(self):
        line = await self.process.stdout.readline()
        if not line:
            raise AgentError("The agent disconnected before completing the turn.")
        return json.loads(line)

    async def close(self):
        if self.process.returncode is not None:
            return
        try:
            self.process.terminate()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(self.process.wait(), 3)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()


async def codex(cwd, session_id, prompt, save_id, publish, ask, *, binary="codex"):
    io = await JsonProcess.start([binary, "app-server", "--stdio"], cwd)

    async def call(number, method, params):
        await io.send({"id": number, "method": method, "params": params})
        while True:
            message = await io.receive()
            if "id" in message and "method" in message:
                await handle_request(message)
            elif message.get("id") == number:
                if "error" in message:
                    raise AgentError(f"Codex rejected {method}.")
                return message["result"]

    async def handle_request(message):
        method, params = message["method"], message.get("params", {})
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
            details = []
            has_action = bool(params.get("command"))
            if params.get("networkApprovalContext"):
                details.append(json.dumps(params["networkApprovalContext"], ensure_ascii=False))
                has_action = True
            else:
                for key in ("command", "cwd", "grantRoot", "additionalPermissions", "reason"):
                    if params.get(key):
                        details.append(str(params[key]))
                if method == "item/fileChange/requestApproval":
                    change = changes.get(params.get("itemId"))
                    if change:
                        details.append(change)
                    has_action = bool(change)
            available = params.get("availableDecisions")
            allow = (available is None or "accept" in available) and has_action
            value = await ask("approval", "\n".join(filter(None, details)), allow=allow)
            result = {"decision": "accept" if value is True and allow else "decline"}
        elif method == "item/permissions/requestApproval":
            requested = params.get("permissions", {})
            value = await ask("approval", json.dumps(requested, ensure_ascii=False), allow=True)
            result = {"permissions": requested if value is True else {}, "scope": "turn"}
        elif method == "item/tool/requestUserInput":
            questions = params.get("questions", [])
            value = await ask("question", "", questions=questions)
            result = {"answers": {q["id"]: {"answers": [answer]}
                                  for q, answer in zip(questions, value or [])}}
        else:
            await io.send({"id": message["id"], "error": {"code": -32601,
                           "message": "Unsupported request"}})
            return
        await io.send({"id": message["id"], "result": result})

    changes = {}
    try:
        await call(1, "initialize", {"clientInfo": {"name": "telegram-hook", "version": "0.1.0"},
                                     "capabilities": {"experimentalApi": True}})
        await io.send({"method": "initialized"})
        settings = {"cwd": cwd, "approvalPolicy": "on-request", "sandbox": "workspace-write"}
        if session_id:
            settings["threadId"] = session_id
            settings["excludeTurns"] = True
        result = await call(2, "thread/resume" if session_id else "thread/start", settings)
        thread = result["thread"]["id"]
        save_id(thread)
        await call(3, "turn/start", {"threadId": thread, "input": [{"type": "text", "text": prompt}]})
        while True:
            message = await io.receive()
            method, params = message.get("method"), message.get("params", {})
            item = params.get("item", {})
            if "id" in message and method:
                await handle_request(message)
            elif method == "item/started" and item.get("type") == "fileChange":
                changes[item["id"]] = json.dumps(item.get("changes", []), ensure_ascii=False)
            elif method == "item/completed" and item.get("type") == "agentMessage":
                publish("agent", item.get("text", ""))
            elif method == "turn/completed":
                status = params["turn"]["status"]
                if status != "completed":
                    raise AgentError(f"Codex turn ended with status {status}.")
                return
    finally:
        await io.close()


async def claude(cwd, session_id, prompt, save_id, publish, ask, *, planning=False, binary="claude"):
    command = [binary, "--print", "--verbose", "--input-format", "stream-json",
               "--output-format", "stream-json", "--permission-prompt-tool", "stdio",
               "--permission-mode", "default"]
    if planning:
        command.extend(["--tools", "Read,Glob,Grep", "--strict-mcp-config"])
    if session_id:
        command.extend(["--resume", session_id])
    io = await JsonProcess.start(command, cwd)
    try:
        await io.send({"type": "user", "message": {"role": "user", "content": prompt},
                       "parent_tool_use_id": None, "session_id": session_id or ""})
        while True:
            message = await io.receive()
            kind = message.get("type")
            if message.get("session_id") and kind in ("system", "result"):
                save_id(message["session_id"])
            if kind == "assistant" and not message.get("parent_tool_use_id"):
                for block in message.get("message", {}).get("content", []):
                    if block.get("type") == "text":
                        publish("agent", block["text"])
            elif kind == "control_request":
                request = message["request"]
                response = {"request_id": message["request_id"], "subtype": "success"}
                if request.get("subtype") != "can_use_tool":
                    response.update(subtype="error", error="Unsupported request")
                else:
                    name, inputs = request["tool_name"], request.get("input", {})
                    value, updated = False, inputs
                    if name == "AskUserQuestion":
                        questions = inputs.get("questions", [])
                        answers = await ask("question", "", questions=questions)
                        if answers:
                            value = True
                            updated = {**inputs, "answers": {
                                q["question"]: answer for q, answer in zip(questions, answers)
                            }}
                    else:
                        value = await ask("approval",
                                          f"{name}\n{json.dumps(inputs, ensure_ascii=False)}",
                                          allow=True, read_only=project_read(cwd, name, inputs),
                                          routine_edit=project_edit(cwd, name, inputs))
                    response["response"] = ({"behavior": "allow", "updatedInput": updated}
                                            if value else {"behavior": "deny",
                                                           "message": "Request denied or expired."})
                await io.send({"type": "control_response", "response": response})
            elif kind == "result":
                if message.get("is_error") or message.get("subtype") != "success":
                    raise AgentError("The Claude Code turn ended with an error.")
                return
    finally:
        await io.close()


AGENTS = {"codex": codex, "claude": claude}
