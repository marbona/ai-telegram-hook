import asyncio
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import telegram_hook as hook
from agents import project_edit, project_read


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        override = patch.object(hook, "ROOT", root)
        override.start()
        self.addCleanup(override.stop)
        self.secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        hook.store(root / "settings.json", {"projects": {"recipewizard": str(root)}, "totp": self.secret})
        self.service = hook.Service("fake-token")

    async def message(self, text, sender=42, group=None):
        await self.service.telegram_update({"message": {
            "text": text, "message_id": 1, "from": {"id": sender},
            "chat": {"type": "private" if group is None else "supergroup", "id": sender if group is None else group},
        }})

    async def callback(self, data, sender=42, group=None):
        await self.service.telegram_update({"callback_query": {
            "id": "test", "data": data, "from": {"id": sender},
            "message": {"message_id": 2, "chat": {"type": "private" if group is None else "supergroup",
                                                 "id": sender if group is None else group}},
        }})

    async def unlock(self):
        await self.message(self.service.local(["pair"]))
        code = hook.totp(self.secret, int(time.time()) // 30)
        await self.message(f"/unlock {code}")
        return code

    async def test_phone_continues_local_thread(self):
        calls = []

        async def agent(cwd, remote_id, prompt, save_id, publish, ask):
            calls.append((remote_id, prompt))
            save_id("thread-123")
            publish("agent", "Completed")

        with patch.dict(hook.AGENTS, {"codex": agent}):
            sid = self.service.local(["new", "recipewizard", "codex"])
            self.service.local(["send", sid, "first task"])
            await self.service.tasks[sid]
            await self.unlock()
            await self.callback(f"select:{sid}")
            await self.message("second task")
            await self.service.tasks[sid]
        self.assertEqual(calls, [(None, "first task"), ("thread-123", "second task")])
        self.assertIn("Telegram: second task",
                      [e["text"] for e in self.service.local(["events", sid, 0])])
        self.assertEqual(hook.Service(None).sessions[sid]["remote_id"], "thread-123")

    async def test_approval_owner_unlock_and_single_use(self):
        sid = self.service.new("recipewizard", "claude")
        code = await self.unlock()
        task = asyncio.create_task(self.service.ask(sid, "approval", "Example command", allow=True))
        await asyncio.sleep(0)
        rid, = self.service.pending
        await self.callback(f"yes:{rid}", sender=43)
        self.assertFalse(task.done())
        await self.message("/lock")
        await self.callback(f"yes:{rid}")
        self.assertFalse(task.done())
        await self.message(f"/unlock {code}")
        self.assertEqual(self.service.control(42).unlock_until, 0)
        self.assertEqual(self.service.answer(rid, True), "Response recorded.")
        with self.assertRaises(ValueError):
            self.service.answer(rid, True)
        self.assertTrue(await task)

    async def test_oversize_action_can_only_be_denied(self):
        sid = self.service.new("recipewizard", "codex")
        task = asyncio.create_task(self.service.ask(sid, "approval",
                                                   "x" * (hook.PREVIEW_LIMIT + 1), allow=True))
        await asyncio.sleep(0)
        rid, = self.service.pending
        with self.assertRaises(ValueError):
            self.service.answer(rid, True)
        self.service.answer(rid, False)
        self.assertFalse(await task)

    async def test_start_new_session_from_telegram_menu(self):
        async def agent(cwd, remote_id, prompt, save_id, publish, ask):
            self.assertIsNone(remote_id)
            self.assertEqual(prompt, "Read the README")
            save_id("new-thread")

        with patch.dict(hook.AGENTS, {"codex": agent}):
            await self.unlock()
            await self.callback("menu:new")
            control = self.service.control(42)
            project = next(iter(control.project_choices))
            await self.callback(f"project:{project}")
            choice = next(key for key, (_, agent) in control.new_choices.items()
                          if agent == "codex")
            await self.callback(f"new:{choice}")
            sid = control.selected
            await self.callback(f"new:{choice}")
            self.assertEqual(list(self.service.sessions), [sid])
            self.assertFalse(self.service.tasks)
            await self.message("Read the README")
            await self.service.tasks[sid]
            self.assertEqual(self.service.sessions[sid]["remote_id"], "new-thread")

    async def test_totp_reference_vector(self):
        self.assertEqual(hook.totp(self.secret, 1), "287082")

    async def test_legacy_state_and_italian_commands_still_work(self):
        sid = self.service.new("recipewizard", "claude")
        self.service.sessions[sid]["approval_mode"] = "lettura"
        self.service.sessions[sid]["events"] = [{"n": 1, "kind": "agente", "text": "Previous response"}]
        self.service.save()
        self.service = hook.Service(None)
        await self.message(self.service.local(["pair"]).replace("/pair", "/abbina"))
        await self.message(f"/sblocca {hook.totp(self.secret, int(time.time()) // 30)}")
        await self.callback(f"select:{sid}")
        await self.message("/ultimo")
        self.assertIn("read", self.service.approval_mode(sid))
        messages = [self.service.outbox.get_nowait()[1] for _ in range(self.service.outbox.qsize())]
        self.assertIn("Previous response", [message.get("text") for message in messages])

    async def test_unlock_stays_open_during_a_turn_and_returns_to_idle_window(self):
        release = asyncio.Event()

        async def agent(*args):
            await release.wait()

        with patch.dict(hook.AGENTS, {"claude": agent}):
            sid = self.service.new("recipewizard", "claude")
            now = time.monotonic()
            control = self.service.control(42)
            self.service.unlock(now, control)
            self.assertFalse(self.service.is_unlocked(now + hook.IDLE_UNLOCK_SECONDS, control))
            self.service.submit(sid, "task", "Telegram")
            self.assertTrue(self.service.is_unlocked(now + hook.IDLE_UNLOCK_SECONDS, control))
            self.assertFalse(self.service.is_unlocked(now + hook.MAX_UNLOCK_SECONDS, control))
            task = self.service.tasks[sid]
            control.idle_unlock_until = now - 1
            release.set()
            await task
            self.assertTrue(self.service.is_unlocked(time.monotonic(), control))
            self.assertFalse(self.service.is_unlocked(control.idle_unlock_until, control))

    async def test_local_turn_does_not_revive_expired_unlock(self):
        async def agent(*args):
            pass

        with patch.dict(hook.AGENTS, {"claude": agent}):
            sid = self.service.new("recipewizard", "claude")
            now = time.monotonic()
            control = self.service.control(42)
            self.service.unlock(now - hook.IDLE_UNLOCK_SECONDS - 1, control)
            self.service.submit(sid, "task", "VS Code")
            self.assertFalse(self.service.is_unlocked(now, control))
            await self.service.tasks[sid]
            self.assertFalse(self.service.is_unlocked(now, control))

    async def test_group_requires_member_and_private_unlock(self):
        group = -100123
        self.service.username = "test_hook_bot"
        await self.message(self.service.local(["pair"]))
        command = self.service.local(["pair", "group"])
        await self.message(command, sender=43, group=group)
        self.assertEqual(self.service.chat_id, 42)
        await self.message(command.replace("/pair", "/pair@test_hook_bot"), group=group)
        self.assertEqual(self.service.chat_id, group)
        member_secret = self.service.local(["member-add", "43"])
        sid = self.service.new("recipewizard", "codex")
        other = self.service.new("recipewizard", "claude")
        await self.callback(f"select:{sid}", sender=43, group=group)
        await self.callback(f"select:{other}", sender=42, group=group)
        await self.callback(f"select:{sid}", sender=44, group=group)
        self.assertNotIn(44, self.service.controls)
        self.assertEqual(self.service.control(42).selected, other)
        code = hook.totp(member_secret, int(time.time()) // 30)
        await self.message(f"/unlock {code}", sender=43, group=group)
        self.assertFalse(self.service.is_unlocked(time.monotonic(), self.service.control(43)))
        await self.message(f"/unlock {code}", sender=43)
        self.assertTrue(self.service.is_unlocked(time.monotonic(), self.service.control(43)))
        self.assertFalse(self.service.is_unlocked(time.monotonic(), self.service.control(42)))
        with patch.object(self.service, "submit") as submit:
            await self.message("/task@test_hook_bot example", sender=43, group=group)
            submit.assert_called_once_with(sid, "example", source="Telegram · 43")
        self.service.local(["member-remove", "43"])
        await self.callback(f"select:{other}", sender=43, group=group)
        self.assertNotIn(43, self.service.controls)

    async def test_two_group_members_manage_the_same_session(self):
        group = -100123
        await self.unlock()
        await self.message(self.service.local(["pair", "group"]), group=group)
        owner_control = self.service.control(42)
        self.service.unlock(time.monotonic(), owner_control)
        member_secret = self.service.local(["member-add", "43"])
        code = hook.totp(member_secret, int(time.time()) // 30)
        await self.message(f"/unlock {code}", sender=43)
        calls = []

        async def agent(cwd, remote_id, prompt, save_id, publish, ask):
            calls.append((remote_id, prompt))
            save_id("shared-thread")
            if remote_id is None:
                self.assertTrue(await ask("approval", "Example operation", allow=True))

        with patch.dict(hook.AGENTS, {"claude": agent}):
            await self.callback("menu:new", group=group)
            project = next(iter(owner_control.project_choices))
            await self.callback(f"project:{project}", group=group)
            key = next(key for key, (_, agent) in owner_control.new_choices.items() if agent == "claude")
            await self.callback(f"new:{key}", group=group)
            sid = owner_control.selected
            _, new_message = next((method, data) for method, data in self.service.outbox._queue
                                  if method == "sendMessage" and "Use /task" in data["text"])
            open_button = new_message["reply_markup"]["inline_keyboard"][0][0]
            await self.callback(open_button["callback_data"], sender=43, group=group)
            self.assertEqual(self.service.control(43).selected, sid)
            await self.message("/task first", group=group)
            task = self.service.tasks[sid]
            await asyncio.sleep(0)
            rid, = self.service.pending
            await self.callback(f"yes:{rid}", sender=43, group=group)
            await task
            await self.message("/task second", sender=43, group=group)
            await self.service.tasks[sid]
        self.assertEqual(calls, [(None, "first"), ("shared-thread", "second")])

    async def test_read_mode_relays_writes(self):
        async def agent(cwd, remote_id, prompt, save_id, publish, ask):
            self.assertTrue(await ask("approval", "ls", allow=True, read_only=True))
            self.assertFalse(await ask("approval", "edit", allow=True))

        with patch.dict(hook.AGENTS, {"claude": agent}):
            sid = self.service.new("recipewizard", "claude")
            await self.unlock()
            await self.callback(f"select:{sid}")
            await self.message("/permissions read")
            await self.message("Check the files")
            task = self.service.tasks[sid]
            await asyncio.sleep(0)
            rid, = self.service.pending
            self.service.answer(rid, False)
            self.assertTrue(await task)
        self.assertIn("read", hook.Service(None).approval_mode(sid))

    def test_shell_read_allowlist(self):
        root = str(hook.ROOT)
        for command in ("ls -la", "cat README.md", "pwd", "wc -l src/main.py"):
            self.assertTrue(project_read(root, "Bash", {"command": command}), command)
        for command in ("cat ../secret", "cat /etc/passwd", "ls > file", "ls && rm x",
                        "cat $(whoami)", "ls --help", "env ls", "git status"):
            self.assertFalse(project_read(root, "Bash", {"command": command}), command)
        self.assertFalse(project_read(root, "Bash", {"command": "ls", "dangerouslyDisableSandbox": True}))

    async def test_plan_needs_single_approval_and_relays_risk(self):
        async def agent(cwd, remote_id, prompt, save_id, publish, ask, *, planning=False):
            if planning:
                self.assertIsNone(await ask("approval", "write", allow=True, routine_edit=True))
                publish("agent", "Update app.py")
            else:
                self.assertIn("Update app.py", prompt)
                self.assertTrue(await ask("approval", "write", allow=True, routine_edit=True))
                self.assertFalse(await ask("approval", "deploy", allow=True))

        with patch.dict(hook.AGENTS, {"claude": agent}):
            sid = self.service.new("recipewizard", "claude")
            await self.unlock()
            await self.callback(f"select:{sid}")
            await self.message("/plan Update the page")
            await self.service.tasks[sid]
            plan = self.service.sessions[sid]["plan"]
            self.assertNotIn(sid, self.service.tasks)
            await self.callback(f"plan:{sid}:{plan['id']}")
            task = self.service.tasks[sid]
            await asyncio.sleep(0)
            rid, = self.service.pending
            self.assertNotIn("plan", self.service.sessions[sid])
            self.service.answer(rid, False)
            self.assertTrue(await task)

    def test_project_edit_allowlist(self):
        root = str(hook.ROOT)
        self.assertTrue(project_edit(root, "Edit", {"file_path": "src/app.ts"}))
        for path in ("../app.ts", ".claude/config.py", "k8s/deploy.py", "package.json",
                     "migrations/001.py", "run.sh", "README.md/../.git/secrets.py"):
            self.assertFalse(project_edit(root, "Write", {"file_path": path}), path)
        self.assertFalse(project_edit(root, "Bash", {"file_path": "src/app.ts"}))
