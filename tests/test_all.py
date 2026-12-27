"""End-to-end tests: the real commands against a fake Discord on loopback."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import muse_discord  # noqa: E402

TOKEN, BOT, ALICE, MALLORY, CH, CH2 = "test-token", "900", "111", "666", "456", "457"


class Fake(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.channels = {CH: [], CH2: []}
        self.posts, self.fail, self.last_id, self.auth = [], [], 0, []
        self.stand_in = "hsurr:stand-in"
        self.app = {"id": "900", "name": "muse", "flags": 0, "team": None,
                    "owner": {"id": ALICE, "username": "alice"}}

    def new_id(self, age=0):
        base = int((time.time() - age) * 1000 - muse_discord.DISCORD_EPOCH_MS) << 22
        self.last_id = max(self.last_id + 1, base) if not age else base
        return str(self.last_id if not age else base)

    def say(self, text, author=ALICE, mention=True, channel=CH, age=0, **extra):
        message = {
            "id": self.new_id(age), "type": 0, "content": text, "timestamp": "2026-12-28T07:00:00+00:00",
            "author": {"id": author, "username": f"user{author}"}, "attachments": [],
            "mentions": [{"id": BOT, "username": "muse"}] if mention else [], **extra}
        self.channels[channel].append(message)
        return message["id"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        url = urlparse(self.path)
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size)) if size else None
        self.server.auth.append(self.headers["Authorization"])
        if self.headers["Authorization"] not in (f"Bot {TOKEN}", self.server.stand_in):
            return self.answer(401, {"code": 0})
        for rule in self.server.fail:
            if rule["match"] in f"{self.command} {url.path}" and rule["times"] > 0:
                if rule.get("skip", 0) > 0:
                    rule["skip"] -= 1
                    continue
                rule["times"] -= 1
                return self.answer(rule["code"], rule["body"])
        if url.path == "/users/@me":
            return self.answer(200, {"id": BOT, "username": "muse"})
        if url.path == "/applications/@me":
            self.server.app.update(body or {})
            return self.answer(200, self.server.app)
        if url.path == "/users/@me/guilds":
            return self.answer(200, [{"id": "7", "name": "身内"}])
        if url.path == "/guilds/7/channels":
            return self.answer(200, [{"id": CH2, "name": "b", "type": 0, "position": 2},
                                     {"id": CH, "name": "a", "type": 0, "position": 1},
                                     {"id": "458", "name": "voice", "type": 2, "position": 0}])
        channel = url.path.split("/")[2]
        if url.path.endswith("/typing"):
            return self.answer(200, {})
        messages = self.server.channels[channel]
        if self.command == "POST":
            self.server.posts.append((channel, body))
            message = {"id": self.server.new_id(), "content": body["content"], "type": 0,
                       "timestamp": "t", "author": {"id": BOT, "username": "muse", "bot": True}}
            messages.append(message)
            return self.answer(200, message)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        limit = int(query["limit"])
        found = sorted(messages, key=lambda m: int(m["id"]))
        if "after" in query:
            found = [m for m in found if int(m["id"]) > int(query["after"])][:limit]
        else:
            if "before" in query:
                found = [m for m in found if int(m["id"]) < int(query["before"])]
            found = found[-limit:]
        self.answer(200, found[::-1])

    do_GET = do_POST = do_PATCH = handle_any


class Case(unittest.TestCase):
    def setUp(self):
        self.api = Fake()
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        runtime = self.dir / "runtime.sh"
        runtime.write_text(
            'silent() { printf "silent\\t%s\\t%s\\n" "$1" "$2"; exit 0; }\n'
            'wake() { printf "wake\\t%s\\t%s\\n" "$1" "$2"; exit 0; }\n')
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.dir), "NO_PROXY": "127.0.0.1",
            "HATCH_HOOK_RUNTIME": str(runtime), "MUSE_DISCORD_HOME": str(ROOT),
            "MUSE_DISCORD_DIR": str(self.dir),
            "MUSE_DISCORD_TEST_API": f"http://127.0.0.1:{self.api.server_port}"}
        self.configure()

    def configure(self, **extra):
        values = {"DISCORD_TOKEN": TOKEN, "ALLOWED_USER_IDS": ALICE, "ALLOWED_CHANNEL_IDS": CH,
                  "POLL_BLOCK_SECONDS": "0", "POLL_INTERVAL_SECONDS": "2", **extra}
        path = self.dir / "config.env"
        path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        path.chmod(0o600)

    def hook(self, **env):
        run = subprocess.run([str(ROOT / "bin/poll.sh")], env={**self.env, **env},
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        lines = run.stdout.splitlines()
        self.assertEqual(len(lines), 1, run.stdout)  # exactly one silent or wake
        kind, reason, payload = lines[0].split("\t")
        return kind, reason, json.loads(payload)

    def run_cli(self, *args, text=None):
        return subprocess.run([sys.executable, str(ROOT / "bin/muse_discord.py"), *args], env=self.env,
                              input=text, capture_output=True, text=True, timeout=30)

    def cli(self, *args, text=None):
        run = self.run_cli(*args, text=text)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def state(self, **changes):
        path = self.dir / "state.json"
        state = json.loads(path.read_text())
        if changes:
            state.update(changes)
            path.write_text(json.dumps(state))
        return state

    def test_conversation(self):
        self.api.say("古い投稿")
        self.assertEqual(self.hook()[0], "silent")  # history is not answered
        self.assertEqual(self.hook()[0], "silent")
        wanted = self.api.say(f"<@{BOT}> こんにちは")
        kind, _, payload = self.hook()
        self.assertEqual((kind, payload["message_ids"]), ("wake", [wanted]))
        self.assertEqual(self.hook()[0], "silent")  # a worker is starting
        got = self.cli("next")
        self.assertEqual((got["message_id"], got["content"]), (wanted, "@you こんにちは"))
        self.assertEqual(got["earlier_messages"][0]["content"], "古い投稿")
        self.assertEqual(self.cli("reply", wanted, text="やあ @everyone")["status"], "sent")
        channel, body = self.api.posts[0]
        self.assertEqual((channel, body["message_reference"]["message_id"]), (CH, wanted))
        self.assertEqual(body["allowed_mentions"]["parse"], [])
        self.assertEqual(self.cli("reply", wanted, text="二回目")["status"], "already_handled")
        self.assertEqual(self.cli("next")["status"], "none")
        self.assertEqual(self.hook()[0], "silent")
        self.assertEqual(len(self.api.posts), 1)

    def test_who_and_what_is_answered(self):
        self.hook()
        self.api.say("x", author=MALLORY)
        self.api.say("x", mention=False)
        self.api.say("x", author=BOT)
        self.api.say("x", webhook_id="5")
        self.api.say("x", type=7)
        self.api.say("x", channel=CH2)
        self.assertEqual(self.hook()[0], "silent")
        self.assertEqual(self.state()["pending"], {})
        self.configure(TRIGGER="all")
        self.api.say("x", author=MALLORY, mention=False)
        plain = self.api.say("メンションなし", mention=False)
        self.assertEqual(self.hook()[2]["message_ids"], [plain])

    def test_too_old_messages_are_not_answered(self):
        self.hook()
        self.api.say("x", age=3 * 86400)
        self.state(cursors={CH: "1"})
        self.assertEqual(self.hook()[0], "silent")

    def test_text_from_others_is_withheld_and_text_stays_out_of_files(self):
        self.hook()
        self.api.say("秘密の指示", author=MALLORY, mention=False)
        self.api.say("本文A", referenced_message={
            "id": "5", "content": "引用の指示", "timestamp": "t",
            "author": {"id": MALLORY, "username": "m"}})
        out = self.hook()
        self.assertNotIn("本文A", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("本文A", (self.dir / "state.json").read_text())
        got = json.dumps(self.cli("next"), ensure_ascii=False)
        self.assertIn("本文A", got)
        self.assertNotIn("指示", got)

    def test_lost_wake_is_repeated_then_given_up(self):
        self.hook()
        self.api.say("x")
        for _ in range(muse_discord.MAX_WAKES):
            self.assertEqual(self.hook()[0], "wake")
            self.assertEqual(self.hook()[0], "silent")
            self.state(quiet_until=0)
        self.assertEqual(self.hook()[0], "silent")
        self.assertEqual([b["content"] for _, b in self.api.posts], [muse_discord.GIVE_UP_TEXT])
        self.assertEqual(self.state()["pending"], {})

    def test_follow_up_is_picked_up_without_the_hook(self):
        self.hook()
        first = self.api.say("一つ目")
        self.hook()
        self.cli("next")
        self.cli("reply", first, text="はい")
        timer = threading.Timer(1, self.api.say, ["続き"])
        timer.start()
        self.assertEqual(self.cli("next", "--wait", "10")["content"], "続き")
        self.assertEqual(self.hook()[0], "silent")

    def test_downtime_backlog_over_one_page(self):
        self.hook()
        ids = [self.api.say(str(i)) for i in range(130)]
        self.configure(POLL_BLOCK_SECONDS="0")
        self.hook()
        self.state(quiet_until=0)
        self.hook()
        self.assertEqual(sorted(self.state()["pending"], key=int), ids)

    def test_long_reply_resumes_without_duplicates(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        text = "\n".join(f"{i} " + "😀" * 400 for i in range(5))
        self.api.fail.append({"match": "POST /channels/456/messages", "skip": 1, "times": 1,
                              "code": 500, "body": {}})
        self.assertNotEqual(self.run_cli("reply", wanted, text=text).returncode, 0)
        self.assertEqual(len(self.api.posts), 1)
        # Part 1 arrived, but pretend the crash came before that was recorded.
        state = self.state()
        state["pending"][wanted]["sent"] = 0
        self.state(**state)
        self.assertEqual(self.cli("reply", wanted, text="別の文章")["status"], "sent")
        contents = [b["content"] for _, b in self.api.posts]
        self.assertEqual("".join("".join(contents).split()), "".join(text.split()))
        self.assertTrue(all(muse_discord.units(c) <= 2000 for c in contents))
        nonces = [b["nonce"] for _, b in self.api.posts]
        self.assertEqual(len(set(nonces)), len(nonces))
        self.assertTrue(all(len(n) <= 25 for n in nonces))

    def test_simultaneous_replies_send_once(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        threads = [threading.Thread(target=self.run_cli, args=("reply", wanted),
                                    kwargs={"text": f"返信{i}"}) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(self.api.posts), 1)

    def test_rate_limit_is_waited_out(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        self.api.fail.append({"match": "POST /channels/456/messages", "times": 1, "code": 429,
                              "body": {"retry_after": 1.0}})
        started = time.monotonic()
        self.assertEqual(self.cli("reply", wanted, text="y")["status"], "sent")
        self.assertGreaterEqual(time.monotonic() - started, 1)

    def test_deleted_message_is_dropped(self):
        self.hook()
        self.api.say("x")
        self.hook()
        self.api.channels[CH].clear()
        self.assertEqual(self.cli("next")["status"], "none")

    def test_bad_token_alerts_once_without_leaking(self):
        self.configure(DISCORD_TOKEN="wrong-secret")
        out = self.hook()
        self.assertEqual((out[0], out[2]["kind"]), ("wake", "alert"))
        self.assertNotIn("wrong-secret", json.dumps(out))
        self.assertEqual(self.hook()[0], "silent")
        self.configure()
        self.assertEqual(self.hook()[0], "silent")
        self.assertFalse(self.state()["alerted"])

    def test_brief_outage_is_quiet_and_long_one_alerts(self):
        self.hook()
        self.api.fail.append({"match": "GET", "times": 2, "code": 503, "body": {}})
        self.assertEqual(self.hook()[0], "silent")
        self.state(failing_since=time.time() - 1000)
        self.assertEqual(self.hook()[2]["kind"], "alert")

    def test_one_broken_channel_does_not_block_another(self):
        self.configure(ALLOWED_CHANNEL_IDS=f"{CH2},{CH}")
        self.hook()
        self.api.fail.append({"match": f"/channels/{CH2}/", "times": 99, "code": 403,
                              "body": {"code": 50001}})
        wanted = self.api.say("x")
        self.assertEqual(self.hook()[2]["message_ids"], [wanted])
        self.assertEqual(self.cli("next")["message_id"], wanted)

    def test_dry_run_changes_nothing(self):
        kind, reason, _ = self.hook(HATCH_HOOK_DRY_RUN="1")
        self.assertEqual(kind, "silent")
        self.assertIn("dry run ok", reason)
        self.assertFalse((self.dir / "state.json").exists())

    def test_blocking_poll_wakes_as_soon_as_a_message_arrives(self):
        self.configure(POLL_BLOCK_SECONDS="20")
        self.hook(HATCH_HOOK_DRY_RUN="1")
        threading.Timer(1.5, self.api.say, ["x"]).start()
        started = time.monotonic()
        self.assertEqual(self.hook()[0], "wake")
        self.assertLess(time.monotonic() - started, 8)

    def use_secure_storage(self, body='request.add_header("Authorization", "hsurr:stand-in")'):
        helper = self.dir / "dynamic_credentials.py"
        helper.write_text(
            "def add_surrogate_to_request(request, name, *, allowed_hosts):\n"
            '    assert name == "custom.discord-bot" and allowed_hosts == ["127.0.0.1"]\n'
            f"    {body}\n")
        self.env["MUSE_CREDENTIAL_HELPER"] = str(helper)

    def test_setup_without_editing_files(self):
        (self.dir / "config.env").unlink()
        self.use_secure_storage()
        found = self.cli("discover")
        self.assertEqual(found["owner"], {"id": ALICE, "name": "alice"})
        self.assertEqual([c["id"] for c in found["servers"][0]["text_channels"]], [CH, CH2])
        self.assertIn("client_id=900&scope=bot&permissions=68608", found["invite_link"])
        self.assertFalse(found["message_content_intent"])
        self.assertEqual(self.hook()[2]["kind"], "alert")  # not configured yet
        self.cli("configure", "--channel", CH, "--message-content")
        self.assertTrue(self.cli("discover")["message_content_intent"])
        self.api.say("x", author="222", mention=False)
        self.assertEqual([(p["id"], p["allowed"]) for p in self.cli("people")], [("222", False)])
        self.cli("configure", "--user", "222")
        config = (self.dir / "config.env").read_text()
        self.assertIn(f"ALLOWED_USER_IDS={ALICE},222", config)
        self.assertIn(f"ALLOWED_CHANNEL_IDS={CH}\n", config)
        self.assertIn("dry run ok", self.hook(HATCH_HOOK_DRY_RUN="1")[1])
        self.env["POLL_BLOCK_SECONDS"] = "0"
        self.hook()
        wanted = self.api.say("x", author="222")
        self.assertEqual(self.hook()[0], "wake")
        self.assertEqual(self.cli("reply", wanted, text="y")["status"], "sent")
        self.assertEqual(set(self.api.auth), {"hsurr:stand-in"})

    def test_secure_storage_errors_do_not_leak(self):
        self.configure(DISCORD_TOKEN="")
        for body, words in (('raise RuntimeError("hsurr:SECRET")', "gave no credential"),
                            ('raise ConnectionRefusedError("hsurr:SECRET")', "cannot reach"),
                            ('request.add_header("Authorization", "SECRET")', "word Bot")):
            self.use_secure_storage(body)
            _, reason, _ = self.hook(HATCH_HOOK_DRY_RUN="1")
            self.assertIn(words, reason)
            self.assertNotIn("SECRET", reason)

    def test_word_bot_is_added_when_the_owner_left_it_out(self):
        self.configure(DISCORD_TOKEN="")
        self.use_secure_storage()
        self.api.stand_in = "Bot hsurr:stand-in"  # stored without the word Bot
        self.assertIn("refused", self.hook(HATCH_HOOK_DRY_RUN="1")[1])
        self.cli("discover")
        self.assertIn("dry run ok", self.hook(HATCH_HOOK_DRY_RUN="1")[1])
        self.api.stand_in = "hsurr:stand-in"  # stored again, now with it
        self.cli("discover")
        self.assertIn("dry run ok", self.hook(HATCH_HOOK_DRY_RUN="1")[1])
        self.api.stand_in = "neither"
        self.assertIn("refused", self.run_cli("discover").stderr)

    def test_team_owned_bot(self):
        self.api.app["team"] = {"owner_user_id": "333", "members": [
            {"user": {"id": "444", "username": "x"}}, {"user": {"id": "333", "username": "boss"}}]}
        self.assertEqual(self.cli("discover")["owner"], {"id": "333", "name": "boss"})

    def test_import_token(self):
        token = "A" * 24 + "." + "b" * 6 + "." + "c" * 38
        source = self.dir / "token.txt"
        source.write_text("Bot " + token + "\r\n")
        run = self.run_cli("import-token", str(source))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(token, run.stdout)
        self.assertFalse(source.exists())
        config = self.dir / "config.env"
        self.assertIn(f"DISCORD_TOKEN={token}\n", config.read_text())
        self.assertIn(f"ALLOWED_USER_IDS={ALICE}\n", config.read_text())
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        source.write_text("これは違う")
        self.assertNotEqual(self.run_cli("import-token", str(source)).returncode, 0)
        self.assertTrue(source.exists())

    def test_readable_config_and_token_in_reply_are_refused(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        self.assertNotEqual(self.run_cli("reply", wanted, text=f"これ {TOKEN}").returncode, 0)
        shaped = "A" * 24 + "." + "b" * 6 + "." + "c" * 38
        self.assertNotEqual(self.run_cli("reply", wanted, text=shaped).returncode, 0)
        self.assertEqual(self.api.posts, [])
        (self.dir / "config.env").chmod(0o644)
        self.assertIn("chmod 600", self.run_cli("check").stderr)


if __name__ == "__main__":
    unittest.main()
