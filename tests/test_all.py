"""End-to-end tests: the real commands against a fake Discord on loopback."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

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
        self.private = set()
        self.threads, self.reactions, self.typed, self.deleted = [], [], [], []
        self.files, self.uploads, self.file_auth = {}, [], []
        self.permissions = sum(muse_discord.PERMISSIONS.values())
        self.cut_at, self.ranges = 0, True  # end every download early; honour Range
        self.stand_in = "hsurr:stand-in"
        self.app = {"id": "900", "name": "muse", "flags": 0, "team": None,
                    "owner": {"id": ALICE, "username": "alice"}}

    def new_id(self, age=0):
        base = int((time.time() - age) * 1000 - muse_discord.DISCORD_EPOCH_MS) << 22
        self.last_id = max(self.last_id + 1, base) if not age else base
        return str(self.last_id if not age else base)

    def start_thread(self, age=0, parent=CH):
        thread = self.new_id(age)
        self.channels[thread] = []
        self.threads.append((thread, parent))
        return thread

    def attach(self, name, data):
        path = f"/files/{len(self.files)}/{quote(name)}"
        self.files[path] = data
        return {"id": "1", "filename": name, "size": len(data), "content_type": "image/png",
                "url": f"http://127.0.0.1:{self.server_port}{path}?ex=signed"}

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
        if not self.headers["User-Agent"].startswith("DiscordBot ("):
            return self.answer(403, {})  # as the real API and file server do
        raw, uploaded = self.rfile.read(size), []
        if self.headers.get_content_type() == "multipart/form-data":
            mail = BytesParser(policy=policy.HTTP).parsebytes(
                f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode() + raw)
            for part in mail.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if name == "payload_json":
                    raw = part.get_payload(decode=True)
                else:
                    uploaded.append((name, part.get_filename(), part.get_payload(decode=True)))
        body = json.loads(raw) if raw else None
        if url.path in self.server.files or url.path.startswith("/embed/"):
            self.server.file_auth.append(self.headers["Authorization"])
            data = self.server.files.get(url.path, b"png")
            wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            if wanted and self.server.ranges:
                start, whole = int(wanted[1]), len(data)
                if start >= whole:
                    return self.answer(416, {})
                data = data[start:int(wanted[2] or whole) + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{start + len(data) - 1}/{whole}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.server.cut_at and "Accept-Encoding" in self.headers:  # urllib, not curl
                data = data[:self.server.cut_at]
            return self.wfile.write(data)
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
            return self.answer(200, [{
                "id": "7", "name": "身内", "permissions": str(self.server.permissions)}])
        if url.path == "/guilds/7/threads/active":
            return self.answer(200, {"members": [], "threads": [
                {"id": t, "parent_id": parent,
                 "type": 12 if t in self.server.private else 11, "last_message_id":
                 max((m["id"] for m in self.server.channels[t]), key=int, default=None)}
                for t, parent in self.server.threads]})
        if url.path == "/guilds/7/channels":
            return self.answer(200, [{"id": CH2, "name": "b", "type": 0, "position": 2},
                                     {"id": CH, "name": "a", "type": 0, "position": 1},
                                     {"id": "458", "name": "voice", "type": 2, "position": 0}])
        channel = url.path.split("/")[2]
        if url.path == f"/channels/{channel}":
            return self.answer(200, {"id": channel, "guild_id": "7",
                                     "name": f"name-{channel}"})
        if "/reactions/" in url.path:
            self.server.reactions.append((channel, *url.path.split("/")[4:7:2]))
            return self.answer(200, None)
        if url.path.endswith("/typing"):
            self.server.typed.append(channel)
            return self.answer(200, {})
        messages = self.server.channels[channel]
        if url.path.count("/") == 4:  # one message
            message = next((m for m in messages if m["id"] == url.path.split("/")[4]), None)
            if not message:
                return self.answer(404, {"code": 10008})
            if self.command == "PATCH":
                message.update(body)
            if self.command == "DELETE":
                messages.remove(message)
            return self.answer(200, message)
        if self.command == "POST":
            self.server.posts.append((channel, body))
            self.server.uploads.append(uploaded)
            message = {"id": self.server.new_id(), "content": body["content"], "type": 0,
                       "message_reference": body.get("message_reference"),
                       "timestamp": "t", "author": {"id": BOT, "username": "muse", "bot": True},
                       "attachments": [{"filename": name} for _, name, _ in uploaded]}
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

    do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = handle_any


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

    def test_reply_without_ping_counts(self):
        self.hook()

        def quote_of(author):
            return {"id": "5", "content": "z", "timestamp": "t",
                    "author": {"id": author, "username": "u"}}
        self.api.say("x", mention=False, type=19, referenced_message=quote_of("222"))
        self.api.say("x", mention=False, type=19, referenced_message=None)  # was deleted
        self.api.say("", mention=False, type=19, referenced_message=quote_of(BOT))  # intent off
        self.api.say("x", mention=False, type=19, referenced_message=quote_of(BOT), author=MALLORY)
        wanted = self.api.say("x", mention=False, type=19, referenced_message=quote_of(BOT))
        self.assertEqual(self.hook()[2]["message_ids"], [wanted])

    def test_owner_chooses_intent_and_memory(self):
        self.api.app["flags"] = 1 << 23  # another flag, which must survive
        for choice, flags in (("on", 1 << 23 | 1 << 19), ("on", 1 << 23 | 1 << 19),
                              ("off", 1 << 23), ("off", 1 << 23)):
            self.cli("configure", "--message-content", choice)
            self.assertEqual(self.api.app["flags"], flags)
            self.assertIn(f"message content intent: {choice}", self.run_cli("check").stdout)
        self.assertIn("share memory: not chosen yet, so off", self.run_cli("check").stdout)
        self.hook()
        self.api.say("x")
        self.assertIs(self.cli("next")["share_memory"], False)
        self.cli("configure", "--share-memory", "on")
        self.assertIs(self.cli("next")["share_memory"], True)
        self.cli("configure", "--trigger", "all")  # other changes leave it alone
        self.assertIs(self.cli("next")["share_memory"], True)
        self.cli("configure", "--share-memory", "off")
        self.assertIs(self.cli("next")["share_memory"], False)

    def ask(self, text="x", channel=CH, **extra):
        self.hook()
        self.state(quiet_until=0)
        message = self.api.say(text, channel=channel, **extra)
        self.assertEqual(self.hook()[2]["message_ids"], [message])
        return message, self.cli("next")

    def test_says_what_it_is_doing_before_the_answer(self):
        wanted, got = self.ask("調べて")
        self.assertEqual(got["already_said"], [])
        before = len(self.api.typed)
        self.assertEqual(self.cli("say", wanted, text="調べてみるね")["left"], 4)
        self.assertEqual(len(self.api.typed), before + 1)  # still shown as typing
        self.assertNotEqual(self.run_cli("say", wanted, text=TOKEN).returncode, 0)
        # This worker dies; the next one learns what was said, and goes on.
        self.state(quiet_until=0)
        self.assertEqual(self.hook()[2]["message_ids"], [wanted])
        self.assertEqual(self.cli("next")["already_said"], ["調べてみるね"])
        self.cli("say", wanted, text="見つけた")
        self.cli("reply", wanted, text="答え")
        self.assertEqual([b["content"] for _, b in self.api.posts],
                         ["調べてみるね", "見つけた", "答え"])
        self.assertEqual(["message_reference" in b for _, b in self.api.posts],
                         [True, False, False])
        self.assertEqual(len({b["nonce"] for _, b in self.api.posts}), 3)
        self.assertEqual(self.cli("say", wanted, text="x")["status"], "already_handled")
        self.assertEqual(self.cli("next")["status"], "none")

    def test_unrecorded_line_is_known_to_the_next_worker(self):
        wanted, _ = self.ask()
        self.cli("say", wanted, text="調べるね")
        state = self.state()
        del state["pending"][wanted]["said"]  # stopped before this was written
        self.state(**state)
        self.assertEqual(self.cli("next")["already_said"], ["調べるね"])

    def test_lines_are_limited_and_not_taken_for_the_answer(self):
        wanted, _ = self.ask()
        for _ in range(muse_discord.MAX_SAY):
            self.cli("say", wanted, text="同じ文")
        self.assertIn("finish with reply", self.run_cli("say", wanted, text="x").stderr)
        self.api.fail.append({"match": "POST /channels/456/messages", "times": 1, "code": 500,
                              "body": {}})
        self.assertNotEqual(self.run_cli("reply", wanted, text="同じ文").returncode, 0)
        self.assertIn("run reply again", self.run_cli("say", wanted, text="x").stderr)
        self.cli("reply", wanted, text="同じ文")
        self.assertEqual(len(self.api.posts), muse_discord.MAX_SAY + 1)

    def test_notes_stay_in_their_channel(self):
        self.configure(ALLOWED_CHANNEL_IDS=f"{CH},{CH2}")
        first, got = self.ask()
        self.assertEqual(got["notes"], [])
        self.assertEqual(self.cli("remember", first, text="土曜に\n集まる")["note_id"], 1)
        self.cli("reply", first, text="覚えた")
        self.cli("remember", first, text="返信の後でも書ける")
        self.assertEqual((self.dir / "notes.json").stat().st_mode & 0o777, 0o600)
        second, got = self.ask()
        self.assertEqual([(n["id"], n["text"]) for n in got["notes"]],
                         [(1, "土曜に 集まる"), (2, "返信の後でも書ける")])
        self.cli("skip", second)
        other, got = self.ask(channel=CH2)
        self.assertEqual(got["notes"], [])
        self.assertEqual(self.cli("forget", other, "1")["status"], "not_found")  # not its own
        self.cli("skip", other)
        self.assertEqual(self.cli("forget", second, "1")["status"], "forgotten")
        self.assertNotEqual(self.run_cli("remember", "12345", text="x").returncode, 0)
        shown = self.cli("notes")["channels"]
        self.assertEqual([(c["channel"], [n["id"] for n in c["notes"]]) for c in shown],
                         [(f"name-{CH}", [2])])

    def test_private_thread_keeps_its_own_notes(self):
        self.hook()
        public, private = self.api.start_thread(), self.api.start_thread()
        self.api.private.add(private)
        for thread, text in ((public, "公開"), (private, "内緒")):
            message, _ = self.ask(channel=thread)
            self.cli("remember", message, text=text)
            self.cli("skip", message)
        message, got = self.ask()
        self.assertEqual([n["text"] for n in got["notes"]], ["公開"])
        self.cli("skip", message)
        _, got = self.ask(channel=private)
        self.assertEqual([n["text"] for n in got["notes"]], ["内緒"])

    def test_new_install_only_talks_until_the_owner_allows_more(self):
        off = dict.fromkeys(muse_discord.ABILITIES, False)
        self.cli("configure", "--trigger", "all")  # an install from before the settings
        for line in ("send files: on", "notes: on"):
            self.assertIn(line, self.run_cli("check").stdout)
        self.configure(ALLOWED_CHANNEL_IDS="")
        self.cli("configure", "--channel", CH)
        wanted, got = self.ask(attachments=[self.api.attach("a.png", b"1")])
        self.assertEqual(got["abilities"], off)
        self.assertNotIn("notes", got)
        self.assertIn("turned notes off", self.run_cli("remember", wanted, text="x").stderr)
        self.assertFalse((self.dir / "notes.json").exists())
        self.assertNotIn("outbox", got)
        path = self.outbox("a.png", b"1")
        self.assertIn("not allowed", self.run_cli("download", wanted).stderr)
        self.assertIn("not allowed", self.run_cli("reply", wanted, "--attach", path).stderr)
        self.assertNotIn("file downloads", self.run_cli("check").stdout)
        self.api.file_auth.clear()
        self.cli("configure", "--receive-files", "on")
        self.assertEqual(self.cli("next")["abilities"], {**off, "receive_files": True})
        self.assertEqual(len(self.cli("download", wanted)["files"]), 1)
        self.assertIn("not allowed", self.run_cli("reply", wanted, "--attach", path).stderr)
        self.cli("configure", "--send-files", "on", "--web-search", "on")
        self.assertEqual(self.cli("reply", wanted, "--attach", path)["status"], "sent")
        self.assertEqual(self.api.file_auth, [None])

    def test_registered_people_are_known_by_id(self):
        record = "/home/hatch/memory/people/hanako.md"
        self.configure(ALLOWED_USER_IDS=f"{ALICE},222")
        self.cli("person", ALICE, "--name", "花子", "--relation", "持ち主の 友人",
                 "--record", record)
        self.cli("person", MALLORY, "--name", "秘密の名前")
        self.assertEqual((self.dir / "persons.json").stat().st_mode & 0o777, 0o600)
        self.hook()
        self.api.say("私は花子です", author="222", mention=False)
        self.api.say("x", author=MALLORY, mention=False)
        wanted = self.api.say("名前を変えた", global_name="別の名前")
        self.hook()
        got = self.cli("next")
        self.assertEqual(got["person"], {"name": "花子", "relation": "持ち主の 友人"})
        for earlier in got["earlier_messages"]:  # a claim, and someone not allowed
            self.assertNotIn("person", earlier)
        self.assertNotIn("秘密の名前", json.dumps(got, ensure_ascii=False))
        self.assertNotIn("person_record", got)  # off unless the owner turns it on
        self.assertNotIn(record, json.dumps(got))
        self.cli("configure", "--person-records", "on")
        self.assertEqual(self.cli("next")["person_record"], record)
        self.assertEqual({p["id"]: p["registered_as"] for p in self.cli("people")},
                         {ALICE: "花子", "222": None, MALLORY: "秘密の名前"})
        self.cli("person", ALICE, "--record", "")
        self.assertNotIn("person_record", self.cli("next"))
        self.cli("person", ALICE, "--remove")
        self.assertNotIn("person", self.cli("next"))
        self.assertEqual(list(self.cli("person")["persons"]), [MALLORY])
        self.cli("skip", wanted)

    def test_person_entries_are_checked(self):
        for wrong in ((ALICE,), ("abc", "--name", "x"), (ALICE, "--name", "あ" * 41),
                      ("--name", "x"), (ALICE, "--name", "x", "--record", "/etc/passwd"),
                      (ALICE, "--name", "x", "--record", "/h/memory/people/../../x"),
                      (ALICE, "--name", "x", "--record", "memory/people/x.md")):
            self.assertNotEqual(self.run_cli("person", *wrong).returncode, 0, wrong)
        self.assertEqual(self.cli("person")["persons"], {})

    def test_note_limits_and_owner_control(self):
        message, _ = self.ask()
        for text in ("", "あ" * 201, f"a {TOKEN}"):
            self.assertNotEqual(self.run_cli("remember", message, text=text).returncode, 0)
        full = [{"id": i, "date": "2026-12-28", "text": "x"} for i in range(1, 31)]
        path = self.dir / "notes.json"
        path.write_text(json.dumps({"last_id": 30, "places": {CH: full}}))
        self.assertIn("already 30", self.run_cli("remember", message, text="x").stderr)
        self.assertEqual(self.cli("notes", "--delete", "3", "--delete", "4")["left"], 28)
        self.assertEqual(self.cli("remember", message, text="x")["note_id"], 31)
        self.cli("configure", "--notes", "off")
        self.assertNotIn("notes", self.cli("next"))
        self.assertIn("turned notes off", self.run_cli("remember", message, text="x").stderr)
        self.assertEqual(self.cli("notes", "--clear")["deleted"], 29)
        self.assertEqual(self.cli("notes"), {"notes": "off", "channels": []})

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
        self.assertIn("client_id=900&scope=bot&permissions=274878008384", found["invite_link"])
        self.assertFalse(found["message_content_intent"])
        self.assertEqual(self.hook()[2]["kind"], "alert")  # not configured yet
        self.cli("configure", "--channel", CH, "--message-content", "on")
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

    def outbox(self, name, data):
        path = self.dir / "outbox" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def test_files_are_sent(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        outbox = Path(self.cli("next")["outbox"])
        self.assertTrue(outbox.is_dir())
        picture, note = bytes(range(256)) * 9 + b"\r\n", b"--x\r\n"
        sent = self.cli("reply", wanted, "--file", self.outbox("t.txt", "どうぞ".encode()),
                        "--attach", self.outbox("絵.png", picture),
                        "--attach", self.outbox("a.txt", note))
        body = self.api.posts[0][1]
        self.assertEqual(body["content"], "どうぞ")
        self.assertEqual([a["filename"] for a in body["attachments"]], ["絵.png", "a.txt"])
        self.assertEqual(self.api.uploads[0],
                         [("files[0]", "絵.png", picture), ("files[1]", "a.txt", note)])
        self.assertEqual(sent["message_ids"], [self.api.channels[CH][-1]["id"]])
        wanted = self.api.say("x")
        self.cli("next")
        self.cli("reply", wanted, "--attach", self.outbox("b.png", picture))  # no text
        self.assertEqual(self.api.posts[1][1]["content"], "")

    def test_only_safe_files_are_sent(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        self.outbox("ok.txt", b"ok")
        (self.dir / "outbox/link").symlink_to(self.dir / "config.env")
        big = self.outbox("big", b"")
        os.truncate(big, muse_discord.FILE_LIMIT + 1)
        for path in (str(self.dir / "config.env"), str(self.dir / "outbox/link"),
                     str(self.dir / "outbox/../config.env"), big, self.outbox("none", b"") + "x",
                     self.outbox("leak.txt", f"a {TOKEN}".encode())):
            run = self.run_cli("reply", wanted, "--attach", path)
            self.assertNotEqual(run.returncode, 0, path)
            self.assertNotIn(TOKEN, run.stderr)
        self.assertEqual(self.api.posts, [])
        self.assertEqual(self.cli("reply", wanted, text="z")["status"], "sent")

    def test_refused_file_can_be_replaced_by_text(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        self.api.fail.append({"match": "POST /channels/456/messages", "times": 1, "code": 403,
                              "body": {"code": 50013}})
        run = self.run_cli("reply", wanted, "--attach", self.outbox("a.png", b"1"))
        self.assertIn("50013", run.stderr)
        self.cli("reply", wanted, text="画像を送れませんでした")
        self.assertEqual([b["content"] for _, b in self.api.posts], ["画像を送れませんでした"])

    def test_file_that_arrived_unrecorded_is_not_sent_twice(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        path = self.outbox("a.png", b"1")
        state = self.state()
        state["pending"][wanted].update(parts=[""], files=[path], sent=0)
        self.state(**state)
        self.api.channels[CH].append({"id": self.api.new_id(), "content": "", "timestamp": "t",
                                      "author": {"id": BOT}, "attachments": [{"filename": "a.png"}]})
        self.assertEqual(self.cli("reply", wanted, "--attach", path)["status"], "sent")
        self.assertEqual(self.api.posts, [])

    def test_files_are_received(self):
        self.hook()
        hidden = self.api.say("x", author=MALLORY, mention=False,
                              attachments=[self.api.attach("bad.png", b"bad")])
        earlier = self.api.say("前の絵", mention=False,
                               attachments=[self.api.attach("前.png", b"before")])
        elsewhere = {**self.api.attach("x", b""), "url": "https://example.com/x"}
        wanted = self.api.say("見て", attachments=[
            self.api.attach("../../e vil.png", b"picture"), elsewhere])
        self.hook()
        got = self.cli("next")
        self.assertEqual(got["attachments"][0],
                         {"filename": "../../e vil.png", "type": "image/png", "bytes": 7})
        good, refused = self.cli("download", wanted)["files"]
        path = Path(good["path"])
        self.assertEqual(path.read_bytes(), b"picture")
        self.assertEqual(path.parent, self.dir / "inbox" / wanted)
        self.assertIn("not on Discord's file server", refused["error"])
        before = self.cli("download", wanted, "--from", earlier)["files"][0]
        self.assertEqual(Path(before["path"]).read_bytes(), b"before")
        self.assertIn("allowlist", self.run_cli("download", wanted, "--from", hidden).stderr)
        self.assertNotEqual(self.run_cli("download", earlier).returncode, 0)
        self.assertEqual(set(self.api.file_auth), {None})  # the token stays with the API
        os.utime(path, (1, 1))
        self.cli("download", wanted, "--from", earlier)
        self.assertFalse(path.exists())

    def download_cut_at(self, cut_at, ranges=True, **env):
        self.hook()
        self.picture = os.urandom(287_107)
        wanted = self.api.say("見て", attachments=[self.api.attach("a.png", self.picture)])
        self.hook()
        self.api.cut_at, self.api.ranges = cut_at, ranges
        self.env.update(env)
        return self.cli("download", wanted)["files"][0]

    def test_cut_download_goes_on_where_it_ended(self):
        result = self.download_cut_at(114_688)  # as seen in the real Muse
        self.assertEqual(Path(result["path"]).read_bytes(), self.picture)
        self.assertTrue(result["complete"])
        self.assertEqual([(a["route"], a["from"], a["got"]) for a in result["attempts"]],
                         [("normal", 0, 114_688), ("continue", 114_688, 114_688),
                          ("continue", 229_376, 57_731)])

    @unittest.skipUnless(shutil.which("curl"), "needs curl")
    def test_curl_is_the_last_resort(self):
        result = self.download_cut_at(114_688, ranges=False)
        self.assertEqual(Path(result["path"]).read_bytes(), self.picture)
        self.assertEqual(result["attempts"][-1]["route"], "curl")

    def test_cut_file_is_never_passed_off_as_whole(self):
        empty = self.dir / "empty"
        empty.mkdir()
        (empty / "python3").symlink_to(sys.executable)
        result = self.download_cut_at(114_688, ranges=False, PATH=str(empty))  # no curl
        self.assertIn("got 114688 of 287107 bytes", result["error"])
        self.assertEqual((result["bytes"], result["complete"]), (114_688, False))
        self.assertNotIn("path", result)

    def test_small_parts_when_open_ended_ones_fail(self):
        api = muse_discord.Discord.__new__(muse_discord.Discord)
        data = os.urandom(100_000)

        def part(url, start=0, length=None):
            if not length:
                raise muse_discord.TemporaryError("cut")
            return start, data[start:start + length], len(data)
        api.fetch_part = part
        got, attempts, error = api.fetch_attachment({"url": "x", "size": len(data)})
        self.assertEqual((got, error), (data, None))
        self.assertEqual([a["route"] for a in attempts], ["normal"] + ["small parts"] * 4)

    def test_size_that_differs_from_the_listed_one_is_marked(self):
        self.hook()
        wanted = self.api.say("x", attachments=[{**self.api.attach("b.png", b"half"), "size": 8}])
        self.hook()
        odd = self.cli("download", wanted)["files"][0]
        self.assertEqual((odd["bytes"], odd["expected_bytes"], odd["complete"]), (4, 8, False))
        self.assertIn("path", odd)

    def test_reaction_edit_and_delete(self):
        self.hook()
        other = self.api.say("別の話", mention=False)
        wanted = self.api.say("x")
        self.hook()
        self.cli("react", wanted, "👍")
        sent = self.cli("reply", wanted, text="まちがい")["message_ids"][0]
        self.cli("react", wanted, "<:neko:77>")  # still possible after the reply
        self.assertEqual(self.api.reactions, [(CH, wanted, "%F0%9F%91%8D"),
                                              (CH, wanted, "neko%3A77")])
        self.assertNotEqual(self.run_cli("react", other, "👍").returncode, 0)
        self.assertNotEqual(self.run_cli("edit", sent, text=f"{TOKEN}").returncode, 0)
        self.assertNotEqual(self.run_cli("edit", sent, text="あ" * 2001).returncode, 0)
        self.cli("edit", sent, text="なおした")
        self.assertEqual(self.api.channels[CH][-1]["content"], "なおした")
        for command in ("edit", "delete"):
            self.assertNotEqual(self.run_cli(command, wanted, text="x").returncode, 0)
        self.cli("delete", sent)
        self.assertEqual([m["id"] for m in self.api.channels[CH]], [other, wanted])

    def test_threads(self):
        old, elsewhere = self.api.start_thread(age=9999), self.api.start_thread(parent=CH2)
        self.api.say("前からある投稿", channel=old, age=5000)
        self.hook()
        self.assertEqual(self.state()["pending"], {})
        self.api.say("x", channel=elsewhere)
        first = self.api.say("x", channel=old)
        new = self.api.start_thread()
        self.api.say("メンションなし", channel=new, mention=False)
        second = self.api.say("y", channel=new)
        self.assertEqual(self.hook()[2]["message_ids"], [first, second])
        self.assertTrue(self.cli("next")["in_thread"])
        self.cli("reply", first, text="a")
        self.cli("next")
        self.cli("reply", second, text="b")
        self.assertEqual([c for c, _ in self.api.posts], [old, new])
        self.state(quiet_until=0)
        third = self.api.say("z", channel=old)
        self.assertEqual(self.hook()[2]["message_ids"], [third])
        self.configure(ALLOWED_CHANNEL_IDS=CH2)
        self.assertNotEqual(self.run_cli("reply", third, text="c").returncode, 0)

    def test_trouble_with_threads_does_not_stop_channels(self):
        self.api.fail.append({"match": "/threads/active", "times": 99, "code": 403,
                              "body": {"code": 50001}})
        self.assertEqual(self.hook()[0], "silent")
        self.api.say("x")
        self.assertEqual(self.hook()[0], "wake")

    def test_typing_is_shown_until_the_answer(self):
        self.hook()
        wanted = self.api.say("x")
        self.hook()
        self.hook()
        self.assertEqual(self.api.typed, [CH, CH])
        self.cli("reply", wanted, text="y")
        self.hook()
        self.assertEqual(len(self.api.typed), 2)
        self.api.say("x")
        self.cli("next")
        state = self.state()
        for item in state["pending"].values():
            item["typing_until"] = 1
        self.state(**state)
        self.hook()
        self.assertEqual(len(self.api.typed), 3)

    def test_missing_permissions_are_shown(self):
        self.assertIn("permissions ok", self.run_cli("check").stdout)
        self.api.permissions = 68608  # what version 0.2 asked for
        self.assertEqual(self.cli("discover")["servers"][0]["missing_permissions"],
                         ["Attach Files", "Add Reactions", "Send Messages in Threads"])
        out = self.run_cli("check").stdout
        self.assertIn("missing permissions: Attach Files", out)
        self.assertIn("file downloads: reachable", out)
        self.api.permissions = muse_discord.ADMINISTRATOR
        self.assertEqual(self.cli("discover")["servers"][0]["missing_permissions"], [])

    def test_token_from_an_old_install_can_move_to_secure_storage(self):
        self.assertIn("token storage: WARNING", self.run_cli("check").stdout)
        self.assertNotEqual(self.run_cli("forget-token").returncode, 0)  # nowhere else yet
        config = self.dir / "config.env"
        self.assertIn(f"DISCORD_TOKEN={TOKEN}\n", config.read_text())
        self.use_secure_storage()
        self.assertEqual(self.cli("forget-token")["status"], "removed")
        self.assertNotIn(TOKEN, config.read_text())
        self.assertNotIn("token storage", self.run_cli("check").stdout)
        self.assertEqual(self.cli("forget-token")["status"], "nothing_to_remove")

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
