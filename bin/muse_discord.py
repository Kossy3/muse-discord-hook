#!/usr/bin/env python3
"""muse-discord-hook: lets a Muse hook watch Discord and a Muse worker reply.

Python standard library only. Talks to Discord (its REST API and file server) and
nothing else.
Message text is never executed, and never written to the state file or to the
hook's output.

  discover              list the bot's owner, invite link, servers and channels
  people                list who has written lately in the allowed channels
  configure ...         save the allowed people and channels (see --help)
  forget-token          removes a token that an old version kept in config.env
  check [--send]        verify the config, the token and channel access
  poll [--dry-run]      used by bin/poll.sh; prints "kind<TAB>reason<TAB>json"
  next [--wait SEC]     used by the worker; prints the oldest unanswered message
  download ID [--from]  used by the worker; saves a message's attachments
  say ID [--file F]     used by the worker; sends a line while still working on it
  reply ID [--file F] [--attach PATH]
                        used by the worker; sends text from F or stdin, and files
  react ID EMOJI        used by the worker; adds a reaction
  edit ID, delete ID    used by the worker; changes a message the bot sent
  remember ID, forget ID NOTE
                        used by the worker; keeps or drops a note for that channel
  person [ID --name N]  for the owner; shows, registers or removes who an account is
  notes [--delete NOTE | --clear]
                        for the owner; shows or deletes the notes
  skip ID               used by the worker; marks a message handled, no reply
  status                show the cursors and unanswered messages (no text)
"""
import argparse
import contextlib
import fcntl
import http.client
import importlib.util
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

VERSION = "0.8.0"
# Discord refuses the default name of Python's urllib with HTTP 403.
USER_AGENT = f"DiscordBot (https://example.com/muse-discord-hook, {VERSION})"
API = "https://discord.com/api/v10"
DISCORD_EPOCH_MS = 1420070400000
MAX_UNITS = 2000          # Discord's limit for one message
STARTUP_QUIET = 300       # after a wake, how long to wait before waking again
WORK_QUIET = 600          # after a worker takes a message
AFTER_REPLY_QUIET = 90    # after a reply, until the worker asks for the next one
MAX_WAKES = 4             # wakes per message before giving up on it
OUTAGE_ALERT = 900        # seconds of failed polls before telling the owner
MESSAGE_CONTENT = 1 << 18 | 1 << 19       # application flags; the second is for small bots
PERMISSIONS = {
    "View Channels": 1 << 10, "Send Messages": 1 << 11, "Read Message History": 1 << 16,
    "Attach Files": 1 << 15, "Add Reactions": 1 << 6, "Send Messages in Threads": 1 << 38,
}
ADMINISTRATOR = 1 << 3
ABILITIES = ("receive_files", "send_files", "web_search")  # besides talking
PRIVATE_THREAD = 12       # channel type
FILE_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")
FILE_LIMIT = 20 * 1024 * 1024     # Discord's default limit for one file
UPLOAD_LIMIT = 24 * 1024 * 1024   # its limit for one request is 25 MiB
DOWNLOAD_LIMIT = 2 * FILE_LIMIT  # members with Nitro can post larger files
SMALL_PART = 32 * 1024    # download step when longer answers do not get through
MAX_SAY = 5               # lines sent on the way to one answer
PERSON_LENGTH = 40        # characters in a registered name or relation
NOTE_LENGTH = 200         # characters in one note
NOTES_PER_CHANNEL = 30    # they are read at every wake, so keep them few
TYPING_EVERY = 8          # the typing sign fades after about 10 seconds
TYPING_FOR = 240          # stop showing it if no answer has come by then
THREADS_EVERY = 10        # seconds between looks for active threads
TOKEN_SHAPE = r"[\w-]{20,}\.[\w-]{5,}\.[\w-]{25,}"
CREDENTIAL = "custom.discord-bot"  # the name in Muse's secure storage
# Muse's own helper for secure storage. Its location has changed between versions.
CREDENTIAL_HELPERS = (
    "/opt/muse/skills/custom-connector-setup/bin/dynamic_credentials.py",
    "/opt/hatch/skills/skill-creator/bin/dynamic_credentials.py",
)
GIVE_UP_TEXT = "うまく返信できませんでした。お手数ですが、もう一度送ってください。"


class ConfigError(Exception):
    """Needs a person to fix it: settings, token or Discord permissions."""


class RefusedToken(ConfigError):
    """Discord answered 401."""


class TemporaryError(Exception):
    """Worth trying again later: network trouble, 5xx, long rate limits."""


# ---------------------------------------------------------------- settings

def config_dir():
    return Path(os.environ.get("MUSE_DISCORD_DIR") or "~/.config/muse-discord").expanduser()


def write_private(path, text):
    """Replace a file in one step, readable by its owner only."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
              encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def save_settings(changes):
    """Set keys in config.env and keep every other line."""
    path = config_dir() / "config.env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [x for x in lines if x.split("=", 1)[0].strip() not in changes]
    lines += [f"{key}={value}" for key, value in changes.items()]
    write_private(path, "\n".join(lines) + "\n")


class Config:
    def __init__(self, setup=False):
        """With setup=True the people and channels may still be missing."""
        self.dir = config_dir()
        values = {}
        path = self.dir / "config.env"
        if path.exists():
            if path.stat().st_mode & 0o077:
                raise ConfigError(f"{path} is readable by others; run: chmod 600 {path}")
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    values[key.strip()] = value.strip().strip("\"'")

        def get(key, default=""):
            return os.environ.get(key) or values.get(key) or default

        def ids(key):
            found = [x.strip() for x in get(key).split(",") if x.strip()]
            if not found and not setup:
                raise ConfigError(f"{key} is empty; run the configure command")
            if not all(x.isascii() and x.isdigit() for x in found):
                raise ConfigError(f"{key} must be numeric Discord IDs separated by commas")
            return list(dict.fromkeys(found))

        def number(key, default, low, high):
            try:
                value = int(get(key, str(default)))
            except ValueError:
                raise ConfigError(f"{key} must be a whole number") from None
            if not low <= value <= high:
                raise ConfigError(f"{key} must be between {low} and {high}")
            return value

        # Empty in new installs: the token is in Muse's secure storage. Versions up
        # to 0.6 could put it here, and those installs keep working.
        self.token = get("DISCORD_TOKEN")
        if self.token and not re.fullmatch(r"[\x21-\x7e]+", self.token):
            raise ConfigError("DISCORD_TOKEN contains invalid characters")
        # Set by discover when the token was stored without the word Bot in front.
        self.add_bot = get("ADD_BOT_PREFIX") == "1"
        self.users = ids("ALLOWED_USER_IDS")
        self.channels = ids("ALLOWED_CHANNEL_IDS")
        self.trigger = get("TRIGGER", "mention")
        if self.trigger not in ("mention", "all"):
            raise ConfigError("TRIGGER must be mention or all")
        # May Muse use a little of what it remembers about the owner? Empty: not asked yet.
        self.share_memory = get("SHARE_MEMORY")
        if self.share_memory not in ("", "on", "off"):
            raise ConfigError("SHARE_MEMORY must be on or off")
        # What Muse may do besides talking. A new install saves "off" for each; an
        # install from before these settings has none of them and stays as it was.
        self.abilities = {}
        for name in ABILITIES:
            value = get(name.upper(), "on")
            if value not in ("on", "off"):
                raise ConfigError(f"{name.upper()} must be on or off")
            self.abilities[name] = value == "on"
        # May Muse look at its own record of a registered person?
        self.person_records = get("PERSON_RECORDS", "off")
        if self.person_records not in ("on", "off"):
            raise ConfigError("PERSON_RECORDS must be on or off")
        self.notes = get("NOTES", "on")  # as above
        if self.notes not in ("on", "off"):
            raise ConfigError("NOTES must be on or off")
        self.block = number("POLL_BLOCK_SECONDS", 240, 0, 540)
        self.interval = number("POLL_INTERVAL_SECONDS", 3, 2, 60)
        self.context = number("CONTEXT_MESSAGES", 15, 0, 50)
        self.max_age = number("MAX_AGE_HOURS", 24, 1, 720) * 3600


# ----------------------------------------------------------------- discord

def load_credential_helper():
    chosen = os.environ.get("MUSE_CREDENTIAL_HELPER")
    for path in [chosen] if chosen else CREDENTIAL_HELPERS:
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("dynamic_credentials", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ConfigError("no bot token: Muse's credential helper was not found, "
                      "and DISCORD_TOKEN is not set")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never carry the token to another address


class Discord:
    def __init__(self, cfg):
        self.token = cfg.token
        self.add_bot = cfg.add_bot
        self.helper = None if cfg.token else load_credential_helper()
        # Only the tests set this. Plain http is accepted for loopback only.
        self.base = os.environ.get("MUSE_DISCORD_TEST_API") or API
        if self.base != API and not re.match(r"http://127\.0\.0\.1:\d+$", self.base):
            raise ConfigError("MUSE_DISCORD_TEST_API must be http://127.0.0.1:PORT")
        ca = os.environ.get("CURL_CA_BUNDLE") or os.environ.get("REQUESTS_CA_BUNDLE")
        context = ssl.create_default_context()
        if ca and os.path.isfile(ca):
            context.load_verify_locations(ca)
        self.opener = urllib.request.build_opener(
            NoRedirect, urllib.request.HTTPSHandler(context=context))
        self.typed_at = self.threads_at = float("-inf")
        self.guilds = {}

    def authorize(self, request):
        if self.token:
            request.add_header("Authorization", f"Bot {self.token}")
            return
        # Adds a stand-in value. Muse swaps in the real token on its way to Discord.
        host = urllib.parse.urlsplit(self.base).hostname
        try:
            self.helper.add_surrogate_to_request(request, CREDENTIAL, allowed_hosts=[host])
        except OSError as error:
            raise TemporaryError(
                f"cannot reach Muse's secure storage ({type(error).__name__})") from None
        except Exception as error:  # the helper's own error types; its text may hold a value
            raise ConfigError(f"Muse's secure storage gave no credential for {CREDENTIAL} "
                              f"({type(error).__name__})") from None
        if self.add_bot:
            request.add_header("Authorization", "Bot " + request.get_header("Authorization", ""))

    def call(self, method, path, body=None, query=None, patience=10, files=()):
        """One API call. `patience` is the total seconds to wait on rate limits.

        `files` is a list of (name, bytes) to upload along with the body.
        """
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        headers = {"User-Agent": USER_AGENT}
        if files:
            boundary = uuid.uuid4().hex
            data, headers["Content-Type"] = (
                multipart(boundary, data, files), f"multipart/form-data; boundary={boundary}")
        elif data is not None:
            headers["Content-Type"] = "application/json"
        while True:
            request = urllib.request.Request(url, data, headers, method=method)
            self.authorize(request)
            try:
                with self.opener.open(request, timeout=90 if files else 15) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as error:
                raw = error.read()
                try:
                    detail = json.loads(raw)
                    detail = detail if isinstance(detail, dict) else {}
                except ValueError:
                    detail = {}
                if error.code == 429:
                    try:
                        wait = float(detail.get("retry_after")
                                     or error.headers.get("Retry-After") or 5) + 0.1
                    except ValueError:
                        wait = 5.0
                    if wait > patience:
                        raise TemporaryError(f"rate limited for {wait:.0f}s") from None
                    patience -= wait
                    time.sleep(wait)
                    continue
                if error.code >= 500:
                    raise TemporaryError(f"Discord returned HTTP {error.code}") from None
                # A JSON body with a code comes from Discord. Anything else is
                # probably a network proxy refusing the connection.
                source = f"Discord code {detail['code']}" if "code" in detail else "no Discord code"
                hint = ""
                if error.code == 401:
                    hint = ("; the token was refused" if self.token else
                            "; the token was refused. Run the discover command; if that fails "
                            "too, enter it again in the secure prompt as the word Bot, a "
                            "space, then the token")
                raise (RefusedToken if error.code == 401 else ConfigError)(
                    f"HTTP {error.code} ({source}) on {method} {path}{hint}") from None
            except (OSError, ValueError) as error:
                # str(error) can hold a proxy URL with credentials: name the type only.
                reason = getattr(error, "reason", error)
                raise TemporaryError(f"cannot reach Discord ({type(reason).__name__})") from None

    def me(self):
        return self.call("GET", "/users/@me")["id"]

    def messages(self, channel, **query):
        return self.call("GET", f"/channels/{channel}/messages", query=query)

    def guild_of(self, channel):
        if channel not in self.guilds:
            self.guilds[channel] = self.call("GET", f"/channels/{channel}").get("guild_id")
        return self.guilds[channel]

    def threads(self, channels):
        """Active threads under the given channels."""
        found = []
        for guild in {self.guild_of(c) for c in channels} - {None}:
            found += self.call("GET", f"/guilds/{guild}/threads/active")["threads"]
        return [t for t in found if t.get("parent_id") in channels and t["id"] not in channels]

    def fetch_part(self, url, start=0, length=None):
        """GET a file, or part of it, without the token: the file server needs none.

        Returns (offset, data, total). The data may be shorter than asked for,
        because a connection that ends early is not an error here.
        """
        self.check_file_url(url)
        headers = {"User-Agent": USER_AGENT}
        if start or length:
            headers["Range"] = f"bytes={start}-{start + length - 1 if length else ''}"
        data, total = bytearray(), None
        try:
            request = urllib.request.Request(url, headers=headers)
            with self.opener.open(request, timeout=30) as response:
                if response.status == 206:
                    part = re.fullmatch(r"bytes (\d+)-\d+/(\d+)",
                                        response.headers.get("Content-Range", ""))
                    if not part or int(part.group(1)) != start:
                        raise TemporaryError("Discord's file server sent another part")
                    total = int(part.group(2))
                else:  # the whole file, also when a part was asked for
                    start, total = 0, int(response.headers.get("Content-Length") or 0) or None
                with contextlib.suppress(OSError, http.client.HTTPException):
                    while len(data) <= DOWNLOAD_LIMIT and (chunk := response.read1(65536)):
                        data += chunk
        except urllib.error.HTTPError as error:
            raise TemporaryError(f"Discord's file server returned HTTP {error.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as error:
            reason = getattr(error, "reason", error)
            raise TemporaryError(
                f"cannot reach Discord's file server ({type(reason).__name__})") from None
        return start, bytes(data), total

    def check_file_url(self, url):
        parsed = urllib.parse.urlsplit(url)
        testing = self.base != API and url.startswith(self.base + "/")
        if not testing and (parsed.scheme != "https" or parsed.hostname not in FILE_HOSTS):
            raise ConfigError("the attachment is not on Discord's file server")

    def fetch_with_curl(self, url):
        """The whole file by another program, in case Python's way is what gets cut."""
        self.check_file_url(url)
        protocol = "=https" if self.base == API else "=http"
        try:
            run = subprocess.run(
                ["curl", "-q", "-sS", "--fail", "--proto", protocol, "--max-time", "60",
                 "--max-filesize", str(DOWNLOAD_LIMIT), "-A", USER_AGENT, "--url", url],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=70)
        except (OSError, subprocess.SubprocessError) as error:
            raise TemporaryError(f"curl did not work ({type(error).__name__})") from None
        if not run.stdout:
            raise TemporaryError(f"curl stopped with code {run.returncode}")
        return run.stdout

    def fetch_attachment(self, attachment):
        """Download an attachment. Returns (data, attempts, error).

        On some networks every connection is cut after some 100 KB. So go on from
        where the last one ended, then in small parts, then with curl.
        """
        url, size = attachment["url"], attachment.get("size") or 0
        if size > DOWNLOAD_LIMIT:
            raise ConfigError("the attachment is too large")
        data, total, attempts, problem = b"", None, [], None
        small, stalled, deadline = False, 0, time.monotonic() + 150
        while stalled < 3 and time.monotonic() < deadline:
            offset, got = len(data), b""
            attempt = {"route": "small parts" if small else "continue" if offset else "normal",
                       "from": offset}
            try:
                start, got, total = self.fetch_part(url, offset, SMALL_PART if small else None)
                if start + len(got) > offset:
                    data = data[:start] + got
            except TemporaryError as error:
                problem = attempt["error"] = str(error)
            attempt["got"] = len(got)
            attempts.append(attempt)
            if len(data) > DOWNLOAD_LIMIT:
                raise ConfigError("the attachment is too large")
            if total and len(data) >= max(total, size):
                return data, attempts, None
            if len(data) > offset:
                stalled = 0
            else:
                small, stalled = True, stalled + 1
                time.sleep(1)
        attempt = {"route": "curl", "from": 0, "got": 0}
        attempts.append(attempt)
        try:
            got = self.fetch_with_curl(url)
            attempt["got"] = len(got)
            data = max(data, got, key=len)
        except TemporaryError as error:
            attempt["error"] = str(error)
        if data and len(data) >= (total or size or 1):
            return data, attempts, None  # all the server has; may differ from `size`
        if data:
            problem = f"the download was cut off: got {len(data)} of {total or size} bytes"
        return data, attempts, problem or "nothing was received"

    def typing(self, channel):
        self.typed_at = time.monotonic()
        with contextlib.suppress(ConfigError, TemporaryError):
            self.call("POST", f"/channels/{channel}/typing", body={}, patience=0)


def multipart(boundary, payload, files):
    chunks = [(b'form-data; name="payload_json"', b"application/json", payload)]
    for index, (name, data) in enumerate(files):
        chunks.append((f'form-data; name="files[{index}]"; filename="{name}"'.encode(),
                       b"application/octet-stream", data))
    mark = b"--" + boundary.encode()
    return b"".join(
        mark + b"\r\nContent-Disposition: " + disposition + b"\r\nContent-Type: " + kind
        + b"\r\n\r\n" + data + b"\r\n" for disposition, kind, data in chunks) + mark + b"--\r\n"


# ------------------------------------------------------------------- state

class Store:
    """state.json, shared by the hook and the worker under a file lock.

    cursors      channel -> newest message ID already looked at
    pending      message ID -> {channel, parent, wakes, said?, parts?, files?, sent?},
                 unanswered; for a thread, parent is the allowed channel it is in,
                 and notes the place its notes belong to if that is not the parent
    handled      message ID -> {channel, notes}, answered lately
    mine         message ID -> channel, sent by the bot lately (edit, delete)
    threads_since  messages in threads count from this point on
    quiet_until  the hook wakes nobody before this time: a worker is starting,
                 working, or waiting for a follow-up
    """

    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.dir = directory
        self.path = directory / "state.json"

    def read(self):
        state = {"cursors": {}, "pending": {}, "quiet_until": 0,
                 "failing_since": 0, "alerted": False, "handled": {}, "mine": {}}
        if self.path.exists():
            try:
                state.update(json.loads(self.path.read_text(encoding="utf-8")))
            except (ValueError, TypeError):
                raise ConfigError(f"{self.path} is damaged; move it away to start fresh") from None
        return state

    @contextlib.contextmanager
    def lock(self, name):
        with open(self.dir / name, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    @contextlib.contextmanager
    def edit(self):
        with self.lock("state.lock"):
            state = self.read()
            yield state
            write_private(self.path, json.dumps(state, ensure_ascii=False))


def allowed(cfg, item):
    return item.get("parent", item["channel"]) in cfg.channels


def notes_place(item):
    """Notes are kept per channel. Threads share them, except private ones."""
    return item.get("notes") or item.get("parent", item["channel"])


def remember(state, key, message_id, value):
    state[key][message_id] = value
    for old in list(state[key])[:-200]:
        del state[key][old]


def message_time(message_id):
    return ((int(message_id) >> 22) + DISCORD_EPOCH_MS) / 1000


def wanted(cfg, bot_id, message):
    """Is this a message Muse should answer?"""
    author = message["author"]
    if author["id"] not in cfg.users or author.get("bot") or message.get("webhook_id"):
        return False
    if message.get("type", 0) not in (0, 19):  # ordinary message, reply
        return False
    if time.time() - message_time(message["id"]) > cfg.max_age:
        return False
    if cfg.trigger == "all" or any(u["id"] == bot_id for u in message.get("mentions", [])):
        return True
    # A reply to the bot with the ping turned off. Without the Message Content
    # Intent such a message comes empty, and there is nothing to answer.
    replied = message.get("referenced_message") or {}
    return (message.get("type") == 19 and replied.get("author", {}).get("id") == bot_id
            and any(message.get(key) for key in ("content", "attachments", "sticker_items")))


def collect(cfg, api, store, bot_id):
    """Look at each channel once and queue new messages for Muse.

    One broken channel does not stop the others; its error is raised at the end.
    """
    cursors = store.read()["cursors"]
    problem = None
    for channel in cfg.channels:
        try:
            if channel not in cursors:
                # First look: start from now, so old messages are not answered.
                latest = api.messages(channel, limit=1)
                with store.edit() as state:
                    state["cursors"].setdefault(channel, latest[0]["id"] if latest else "0")
                continue
            found = api.messages(channel, after=cursors[channel], limit=100)
        except (ConfigError, TemporaryError) as error:
            problem = problem or error
            continue
        queue(cfg, store, bot_id, channel, channel, found)
    # Threads are an extra: trouble with them must not stop the channels.
    with contextlib.suppress(ConfigError, TemporaryError):
        collect_threads(cfg, api, store, bot_id)
    if problem:
        raise problem


def collect_threads(cfg, api, store, bot_id):
    if time.monotonic() - api.threads_at < THREADS_EVERY:
        return
    api.threads_at = time.monotonic()
    threads = api.threads(cfg.channels)
    with store.edit() as state:
        now = int(time.time() * 1000 - DISCORD_EPOCH_MS) << 22
        since = state.setdefault("threads_since", str(now))
        cursors = dict(state["cursors"])
    for thread in threads:
        # A new thread is read from its start, an old one from when we began to look.
        cursor = cursors.get(thread["id"]) or str(max(int(since), int(thread["id"]) - 1))
        latest = thread.get("last_message_id")
        if not latest or int(latest) <= int(cursor):
            continue
        with contextlib.suppress(ConfigError, TemporaryError):  # try the other threads
            found = api.messages(thread["id"], after=cursor, limit=100)
            queue(cfg, store, bot_id, thread["id"], thread["parent_id"],
                  found or [{"id": latest}], private=thread.get("type") == PRIVATE_THREAD)


def queue(cfg, store, bot_id, channel, parent, found, private=False):
    """Move the cursor past `found` and add the messages Muse should answer."""
    if not found:
        return
    with store.edit() as state:
        # The hook and the worker can fetch the same message. Only the first
        # to get here is past the cursor, so it is queued once.
        seen = int(state["cursors"].get(channel, "0"))
        for message in sorted(found, key=lambda m: int(m["id"])):
            if int(message["id"]) > seen and "author" in message and wanted(cfg, bot_id, message):
                state["pending"][message["id"]] = {
                    "channel": channel, "parent": parent, "wakes": 0,
                    "notes": channel if private else parent}
        newest = max(int(m["id"]) for m in found)
        state["cursors"][channel] = str(max(seen, newest))


def oldest_first(pending):
    return sorted(pending, key=int)


# -------------------------------------------------------------------- hook

def poll_pass(cfg, api, store, bot_id, dry_run):
    """One check. Returns (reason, payload) to wake a worker, or None."""
    if dry_run:
        for channel in cfg.channels:
            api.messages(channel, limit=1)
        return None
    state = store.read()
    if state["quiet_until"] > time.time():
        # The worker does its own fetching. Show that an answer is on its way.
        if time.monotonic() - api.typed_at >= TYPING_EVERY:
            for message_id in oldest_first(state["pending"])[:1]:
                item = state["pending"][message_id]
                if item.get("typing_until", 0) > time.time():
                    api.typing(item["channel"])
        return None

    problem = None
    try:
        collect(cfg, api, store, bot_id)
    except (ConfigError, TemporaryError) as error:
        problem = error

    given_up, wake = [], None
    with store.edit() as state:
        if not problem:
            state["failing_since"], state["alerted"] = 0, False
        pending, now = state["pending"], time.time()
        if pending and state["quiet_until"] <= now:
            for message_id in oldest_first(pending):
                if not allowed(cfg, pending[message_id]):
                    del pending[message_id]
                elif pending[message_id]["wakes"] >= MAX_WAKES:
                    given_up.append((message_id, pending.pop(message_id)))
                else:
                    pending[message_id]["wakes"] += 1
                    pending[message_id]["typing_until"] = now + TYPING_FOR
            if pending:
                state["quiet_until"] = now + STARTUP_QUIET
                ids = oldest_first(pending)
                wake = ("new Discord messages",
                        {"kind": "messages", "count": len(ids), "message_ids": ids[:20]})
    for message_id, item in given_up:
        if not item.get("sent"):
            with contextlib.suppress(ConfigError, TemporaryError):
                send_part(api, item["channel"], message_id, 0, GIVE_UP_TEXT)
    if wake:
        with contextlib.suppress(KeyError):
            api.typing(store.read()["pending"][wake[1]["message_ids"][0]]["channel"])
        return wake
    if problem:
        raise problem
    return None


def alert_once(store, error, immediate):
    """Wake a worker to tell the owner, once per outage."""
    with store.edit() as state:
        now = time.time()
        state["failing_since"] = state["failing_since"] or now
        if state["alerted"] or not (immediate or now - state["failing_since"] >= OUTAGE_ALERT):
            return None
        state["alerted"] = True
    return "Discord connection needs attention", {"kind": "alert", "error": str(error)}


def cmd_poll(args):
    def emit(kind, reason, payload):
        print(kind, re.sub(r"\s+", " ", reason), json.dumps(payload), sep="\t")

    store = None
    try:
        store = Store(config_dir())
        cfg = Config()
        api = Discord(cfg)
        bot_id = api.me()
        deadline = time.monotonic() + (0 if args.dry_run else cfg.block)
        while True:
            wake = poll_pass(cfg, api, store, bot_id, args.dry_run)
            if wake:
                return emit("wake", *wake)
            if args.dry_run:
                return emit("silent", f"dry run ok, {len(cfg.channels)} channel(s) readable", {})
            if time.monotonic() + cfg.interval > deadline:
                return emit("silent", "no new messages", {})
            time.sleep(cfg.interval)
    except (ConfigError, TemporaryError) as error:
        alert = None
        if store and not args.dry_run:
            with contextlib.suppress(ConfigError):
                alert = alert_once(store, error, isinstance(error, ConfigError))
        if alert:
            return emit("wake", *alert)
        emit("silent", f"error: {error}", {})


# ------------------------------------------------------------------ worker

def readable(cfg, bot_id, message, persons):
    """A message as the worker sees it. Text from people not allowed is left out."""
    author = message["author"]
    mine = author["id"] == bot_id
    result = {
        "message_id": message["id"],
        "author_id": author["id"],
        "author": "(you)" if mine else author.get("global_name") or author["username"],
        "created_at": message["timestamp"],
    }
    if not mine and author["id"] not in cfg.users:
        result["author"] = "(someone not on the allowlist)"
        result["content"] = None
        return result
    if author["id"] in persons:
        result["person"] = {k: v for k, v in persons[author["id"]].items() if k != "record"}
    text = message.get("content", "")
    for user in message.get("mentions", []):
        name = "you" if user["id"] == bot_id else user.get("global_name") or user["username"]
        text = re.sub(rf"<@!?{user['id']}>", lambda _, n=name: "@" + n, text)
    result["content"] = text
    if message.get("attachments"):
        result["attachments"] = [
            {"filename": a["filename"], "type": a.get("content_type"), "bytes": a.get("size")}
            for a in message["attachments"]]
    return result


def read_persons(cfg):
    """Discord user ID -> {name, relation?, record?}, registered by the owner."""
    path = cfg.dir / "persons.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise ConfigError(f"{path} is damaged; move it away to start fresh") from None


def take(cfg, api, store, bot_id):
    """The oldest unanswered message with recent conversation, or None."""
    while True:
        with store.edit() as state:
            ids = oldest_first(state["pending"])
            if not ids:
                return None
            message_id, item = ids[0], state["pending"][ids[0]]
            if not allowed(cfg, item):
                del state["pending"][message_id]
                continue
            channel = item["channel"]
            item["typing_until"] = time.time() + TYPING_FOR
            state["quiet_until"] = time.time() + WORK_QUIET
        # "before" is exclusive, so +1 makes the wanted message the first result.
        recent = api.messages(channel, before=str(int(message_id) + 1), limit=cfg.context + 1)
        if recent and recent[0]["id"] == message_id:
            break
        with store.edit() as state:  # deleted before anyone read it
            state["pending"].pop(message_id, None)
    api.typing(channel)
    message = recent[0]
    persons = read_persons(cfg)
    result = {"status": "message", **readable(cfg, bot_id, message, persons)}
    record = persons.get(message["author"]["id"], {}).get("record")
    if record and cfg.person_records == "on":
        result["person_record"] = record
    if message.get("referenced_message"):
        result["in_reply_to"] = readable(cfg, bot_id, message["referenced_message"], persons)
    result["earlier_messages"] = [
        readable(cfg, bot_id, m, persons) for m in reversed(recent[1:])]
    result["in_thread"] = item.get("parent", channel) != channel
    # A worker before this one may have sent something and then stopped.
    said = [m for m in api.messages(channel, after=message_id, limit=100)
            if m["author"]["id"] == bot_id and (
                m["id"] in item.get("said", [])
                or (m.get("message_reference") or {}).get("message_id") == message_id)]
    result["already_said"] = [m["content"] for m in reversed(said)]
    if cfg.notes == "on":
        result["notes"] = read_notes(cfg)["places"].get(notes_place(item), [])
    result["share_memory"] = cfg.share_memory == "on"
    result["abilities"] = cfg.abilities
    if cfg.abilities["send_files"]:
        result["outbox"] = str(cfg.dir / "outbox")
    result["more_waiting"] = len(ids) - 1
    return result


def cmd_next(args):
    cfg = Config()
    api, store = Discord(cfg), Store(cfg.dir)
    bot_id = api.me()
    tidy(cfg.dir / "outbox")
    deadline = time.monotonic() + args.wait
    while True:
        # Keep the hook from waking a second worker while this one is here.
        with store.edit() as state:
            state["quiet_until"] = max(state["quiet_until"], time.time() + 60)
        # One unreadable channel must not stop answers in the others; the hook reports it.
        with contextlib.suppress(ConfigError, TemporaryError):
            collect(cfg, api, store, bot_id)
        result = take(cfg, api, store, bot_id)
        if result:
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return
        if time.monotonic() + cfg.interval > deadline:
            break
        time.sleep(cfg.interval)
    with store.edit() as state:
        # The hook may have queued something since the last look; it wakes for it.
        state["quiet_until"] = 0
    print(json.dumps({"status": "none"}))


def units(text):
    return len(text.encode("utf-16-le")) // 2


def split(text):
    """Split into parts Discord accepts, at a line break or space if possible."""
    parts, text = [], text.strip()
    while units(text) > MAX_UNITS:
        end = used = 0
        while used + units(text[end]) <= MAX_UNITS:
            used += units(text[end])
            end += 1
        for mark in ("\n", "。", " "):
            at = text.rfind(mark, end // 2, end)
            if at > 0:
                end = at + 1
                break
        parts.append(text[:end].strip())
        text = text[end:].strip()
    return [p for p in parts + [text] if p]


def check_outgoing(cfg, text):
    if (cfg.token and cfg.token in text) or "hsurr:" in text or re.search(TOKEN_SHAPE, text):
        raise ConfigError("the reply contains something shaped like a token; not sent")


def read_text(args):
    if args.file:
        return Path(args.file).read_text(encoding="utf-8")
    return sys.stdin.buffer.read().decode("utf-8")


def tidy(directory):
    """Make a working folder, and drop files left in it for more than a day."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in list(directory.rglob("*")):
        if time.time() - path.lstat().st_mtime > 86400:
            with contextlib.suppress(OSError):  # a folder that still holds files stays
                path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()


def load_uploads(cfg, paths):
    """Read files to send. Only files put in the outbox folder can leave the VM."""
    outbox = (cfg.dir / "outbox").resolve()
    if len(paths) > 10:
        raise ConfigError("Discord takes at most 10 files in one message")
    files = []
    for path in paths:
        path = Path(path).expanduser().resolve()
        if not path.is_relative_to(outbox):
            raise ConfigError(f"only files in {outbox} can be sent")
        if not path.is_file():
            raise ConfigError(f"{path.name} is not a file in the outbox folder")
        if path.stat().st_size > FILE_LIMIT:
            raise ConfigError(f"{path.name} is over Discord's 20 MiB limit")
        data = path.read_bytes()
        if b"hsurr:" in data or (cfg.token and cfg.token.encode() in data):
            raise ConfigError(f"{path.name} contains a token; not sent")
        files.append((re.sub(r'[\x00-\x1f"\\]', "_", path.name), data))
    if sum(len(data) for _, data in files) > UPLOAD_LIMIT:
        raise ConfigError("the files are over 24 MiB together; send fewer")
    return files


def send_part(api, channel, message_id, index, text, files=(), first=None):
    """`index` makes the nonce. The first message sent is shown as a reply."""
    body = {
        "content": text,
        "allowed_mentions": {"parse": [], "replied_user": False},
        "nonce": f"{message_id}-{index}"[:25],
        "enforce_nonce": True,
    }
    if index == 0 if first is None else first:
        body["message_reference"] = {"message_id": message_id, "fail_if_not_exists": False}
    if files:
        body["attachments"] = [{"id": i, "filename": name} for i, (name, _) in enumerate(files)]
    return api.call("POST", f"/channels/{channel}/messages", body=body, patience=60, files=files)


def cmd_say(args):
    cfg = Config()
    text = read_text(args).strip()
    if not text or units(text) > MAX_UNITS:
        raise ConfigError("the text must have 1 to 2000 characters")
    check_outgoing(cfg, text)
    api, store = Discord(cfg), Store(cfg.dir)
    with store.lock("send.lock"):
        item = store.read()["pending"].get(args.message_id)
        if not item:
            print(json.dumps({"status": "already_handled"}))
            return
        if not allowed(cfg, item):
            raise ConfigError("that channel is no longer allowed")
        if "parts" in item:
            raise ConfigError("the answer is already being sent; run reply again to finish it")
        count = len(item.get("said", []))
        if count >= MAX_SAY:
            raise ConfigError(f"{MAX_SAY} lines were already sent; finish with reply")
        message = send_part(api, item["channel"], args.message_id, f"s{count}", text,
                            first=count == 0)
        with store.edit() as state:
            state["pending"][args.message_id].setdefault("said", []).append(message["id"])
            state["pending"][args.message_id]["typing_until"] = time.time() + TYPING_FOR
            state["quiet_until"] = time.time() + WORK_QUIET
            remember(state, "mine", message["id"], item["channel"])
    api.typing(item["channel"])  # still working on it
    print(json.dumps({"status": "sent", "message_id": message["id"],
                      "left": MAX_SAY - count - 1}))


def cmd_reply(args):
    cfg = Config()
    tidy(cfg.dir / "outbox")
    text = "" if args.attach and not args.file else read_text(args)
    parts = split(text) or ([""] if args.attach else [])
    if args.attach and not cfg.abilities["send_files"]:
        raise ConfigError("the owner has not allowed sending files")
    if not parts:
        raise ConfigError("the reply is empty")
    check_outgoing(cfg, text)
    load_uploads(cfg, args.attach)
    api, store = Discord(cfg), Store(cfg.dir)
    sent_ids = []
    with store.lock("send.lock"):
        with store.edit() as state:
            item = state["pending"].get(args.message_id)
            if not item:
                print(json.dumps({"status": "already_handled"}))
                return
            if not allowed(cfg, item):
                raise ConfigError("that channel is no longer allowed")
            # An earlier try may have stopped halfway: finish that text, not this one.
            # If Discord refused it, nothing is half done and the rest can change.
            resuming, refused = "parts" in item, item.pop("refused", False)
            if not resuming or (refused and not item["sent"]):
                item["parts"], item["files"], item["sent"] = parts, args.attach, 0
            elif refused:
                item["files"] = args.attach
            parts, paths, sent = item["parts"], item.get("files", []), item.get("sent", 0)
            channel, said = item["channel"], item.get("said", [])
            state["quiet_until"] = time.time() + WORK_QUIET

        def record(message, count):
            sent_ids.append(message["id"])
            with store.edit() as state:
                state["pending"][args.message_id]["sent"] = count
                remember(state, "mine", message["id"], channel)

        files = load_uploads(cfg, paths)
        last = len(parts) - 1
        if resuming and sent < len(parts):
            # The last part may have arrived without being recorded.
            bot_id = api.me()
            for message in api.messages(channel, after=args.message_id, limit=100):
                if (message["author"]["id"] == bot_id and message["id"] not in said
                        and message["content"].strip() == parts[sent]
                        and len(message.get("attachments", [])) == (
                            len(files) if sent == last else 0)):
                    sent += 1
                    record(message, sent)
                    break
        for index in range(sent, len(parts)):
            try:
                message = send_part(api, channel, args.message_id, index, parts[index],
                                    files if index == last else (), index == 0 and not said)
            except ConfigError:
                with store.edit() as state:
                    state["pending"][args.message_id]["refused"] = True
                raise
            record(message, index + 1)
        finish(store, args.message_id)
    print(json.dumps({"status": "sent", "parts": len(parts), "message_ids": sent_ids}))


def where(store, message_id, *keys):
    """The channel of a message the worker may act on."""
    state = store.read()
    for key in keys:
        if message_id in state[key]:
            found = state[key][message_id]
            return found["channel"] if isinstance(found, dict) else found
    raise ConfigError("that message is not one this command can act on")


def cmd_download(args):
    cfg = Config()
    if not cfg.abilities["receive_files"]:
        raise ConfigError("the owner has not allowed receiving files")
    api, store = Discord(cfg), Store(cfg.dir)
    channel = where(store, args.message_id, "pending", "handled")
    target = args.source or args.message_id
    if not (target.isascii() and target.isdigit()):
        raise ConfigError("--from takes a message ID")
    message = api.call("GET", f"/channels/{channel}/messages/{target}")
    if message["author"]["id"] not in (*cfg.users, api.me()):
        raise ConfigError("that message is from someone not on the allowlist")
    inbox = cfg.dir / "inbox"
    tidy(inbox)
    folder, results = inbox / target, []
    folder.mkdir(exist_ok=True, mode=0o700)
    for number, attachment in enumerate(message.get("attachments", []), 1):
        result = {"filename": attachment["filename"], "type": attachment.get("content_type")}
        try:
            data, attempts, error = api.fetch_attachment(attachment)
        except ConfigError as refused:
            data, attempts, error = b"", [], str(refused)
        result["bytes"], result["expected_bytes"] = len(data), attachment.get("size")
        result["complete"] = not error and len(data) == attachment.get("size", len(data))
        result["attempt_count"] = len(attempts)
        result["attempts"] = attempts[:6] + attempts[6:][-3:]
        if error:
            result["error"] = error
        else:
            name = re.sub(r"[^\w.-]", "_", attachment["filename"])[-80:]
            path = folder / f"{number}-{name}"
            path.write_bytes(data)
            path.chmod(0o600)
            result["path"] = str(path)
        results.append(result)
    show({"status": "downloaded", "files": results})


def cmd_react(args):
    cfg = Config()
    channel = where(Store(cfg.dir), args.message_id, "pending", "handled")
    custom = re.fullmatch(r"<a?:(\w+:\d+)>", args.emoji)
    emoji = urllib.parse.quote(custom.group(1) if custom else args.emoji, safe="")
    Discord(cfg).call(
        "PUT", f"/channels/{channel}/messages/{args.message_id}/reactions/{emoji}/@me")
    print(json.dumps({"status": "reacted"}))


def cmd_edit(args):
    cfg = Config()
    channel = where(Store(cfg.dir), args.message_id, "mine")
    text = read_text(args).strip()
    if not text or units(text) > MAX_UNITS:
        raise ConfigError("an edited message must have 1 to 2000 characters")
    check_outgoing(cfg, text)
    Discord(cfg).call("PATCH", f"/channels/{channel}/messages/{args.message_id}",
                      body={"content": text, "allowed_mentions": {"parse": []}})
    print(json.dumps({"status": "edited"}))


def cmd_delete(args):
    cfg = Config()
    store = Store(cfg.dir)
    channel = where(store, args.message_id, "mine")
    Discord(cfg).call("DELETE", f"/channels/{channel}/messages/{args.message_id}")
    with store.edit() as state:
        state["mine"].pop(args.message_id, None)
    print(json.dumps({"status": "deleted"}))


def finish(store, message_id):
    with store.edit() as state:
        found = state["pending"].pop(message_id, None)
        if found:
            remember(state, "handled", message_id,
                     {"channel": found["channel"], "notes": notes_place(found)})
        state["quiet_until"] = time.time() + AFTER_REPLY_QUIET
    return found


def read_notes(cfg):
    path = cfg.dir / "notes.json"
    if not path.exists():
        return {"last_id": 0, "places": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise ConfigError(f"{path} is damaged; move it away to start fresh") from None


@contextlib.contextmanager
def edit_notes(cfg, store):
    with store.lock("notes.lock"):
        notes = read_notes(cfg)
        yield notes
        write_private(cfg.dir / "notes.json", json.dumps(notes, ensure_ascii=False))


def place_of(store, message_id):
    """Where the notes for a message belong. The worker cannot choose another place."""
    state = store.read()
    item = state["pending"].get(message_id) or state["handled"].get(message_id)
    if not isinstance(item, dict):
        raise ConfigError("that message is not one this command can act on")
    return notes_place(item)


def drop_note(notes, place, note_id):
    kept = [n for n in notes["places"].get(place, []) if n["id"] != note_id]
    found = len(kept) < len(notes["places"].get(place, []))
    if kept:
        notes["places"][place] = kept
    else:
        notes["places"].pop(place, None)
    return found


def cmd_remember(args):
    cfg = Config()
    if cfg.notes == "off":
        raise ConfigError("the owner has turned notes off")
    text = " ".join(read_text(args).split())
    if not 1 <= len(text) <= NOTE_LENGTH:
        raise ConfigError(f"a note must have 1 to {NOTE_LENGTH} characters")
    check_outgoing(cfg, text)
    store = Store(cfg.dir)
    place = place_of(store, args.message_id)
    with edit_notes(cfg, store) as notes:
        here = notes["places"].setdefault(place, [])
        if len(here) >= NOTES_PER_CHANNEL:
            raise ConfigError(f"there are already {NOTES_PER_CHANNEL} notes here; "
                              "forget one that matters less first")
        notes["last_id"] += 1
        here.append({"id": notes["last_id"], "date": time.strftime("%Y-%m-%d"), "text": text})
        note_id = notes["last_id"]
    print(json.dumps({"status": "remembered", "note_id": note_id}))


def cmd_forget(args):
    cfg = Config()
    store = Store(cfg.dir)
    place = place_of(store, args.message_id)
    with edit_notes(cfg, store) as notes:
        found = drop_note(notes, place, args.note_id)
    print(json.dumps({"status": "forgotten" if found else "not_found"}))


def cmd_notes(args):
    cfg = Config(setup=True)
    if args.delete or args.clear:
        with edit_notes(cfg, Store(cfg.dir)) as notes:
            before = sum(map(len, notes["places"].values()))
            if args.clear:
                notes["places"] = {}
            for note_id in args.delete or []:
                for place in list(notes["places"]):
                    drop_note(notes, place, note_id)
            left = sum(map(len, notes["places"].values()))
        show({"status": "deleted", "deleted": before - left, "left": left})
        return
    places, api = [], None
    for place, notes in read_notes(cfg)["places"].items():
        name = None
        with contextlib.suppress(ConfigError, TemporaryError):  # the name is a nicety
            api = api or Discord(cfg)
            name = api.call("GET", f"/channels/{place}").get("name")
        places.append({"channel": name, "channel_id": place, "notes": notes})
    show({"notes": cfg.notes, "channels": places})


def cmd_skip(args):
    found = finish(Store(Config().dir), args.message_id)
    print(json.dumps({"status": "skipped" if found else "already_handled"}))


# ------------------------------------------------------------------- setup

def show(result):
    print(json.dumps(result, ensure_ascii=False, indent=1))


def owner_of(application):
    """The person who made the bot; for a team's bot, the team's owner."""
    team = application.get("team")
    if not team:
        owner = application["owner"]
        return {"id": owner["id"], "name": owner.get("global_name") or owner["username"]}
    for member in team.get("members", []):
        user = member["user"]
        if user["id"] == team["owner_user_id"]:
            return {"id": user["id"], "name": user.get("global_name") or user["username"]}
    return {"id": team["owner_user_id"], "name": None}


def missing_permissions(guild):
    """Permissions the bot lacks in a server (channel settings can still differ)."""
    held = int(guild["permissions"])
    if held & ADMINISTRATOR:
        return []
    return [name for name, bit in PERMISSIONS.items() if not held & bit]


def first_call(api):
    """Get the bot's application, and learn how its token was stored."""
    try:
        return api.call("GET", "/applications/@me")
    except RefusedToken:
        if api.token:
            raise
    # Discord wants "Bot TOKEN". The owner may have stored it with or without
    # the word Bot, which cannot be seen from here, so try the other form.
    api.add_bot = not api.add_bot
    application = api.call("GET", "/applications/@me")
    save_settings({"ADD_BOT_PREFIX": "1" if api.add_bot else "0"})
    return application


def cmd_discover(_args):
    api = Discord(Config(setup=True))
    application = first_call(api)
    servers = []
    for guild in api.call("GET", "/users/@me/guilds"):
        channels = api.call("GET", f"/guilds/{guild['id']}/channels")
        servers.append({
            "name": guild["name"],
            "missing_permissions": missing_permissions(guild),
            "text_channels": [
                {"id": c["id"], "name": c["name"]}
                for c in sorted(channels, key=lambda c: c.get("position", 0)) if c["type"] == 0]})
    show({
        "bot": application["name"],
        "owner": owner_of(application),
        "message_content_intent": bool(application.get("flags", 0) & MESSAGE_CONTENT),
        "invite_link": "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode({
            "client_id": application["id"], "scope": "bot",
            "permissions": sum(PERMISSIONS.values())}),
        "servers": servers,
    })


def cmd_people(_args):
    cfg = Config(setup=True)
    if not cfg.channels:
        raise ConfigError("choose the channels first, with the configure command")
    api, people, persons = Discord(cfg), {}, read_persons(cfg)
    for channel in cfg.channels:
        for message in api.messages(channel, limit=100):
            author = message["author"]
            if not author.get("bot") and not message.get("webhook_id"):
                people[author["id"]] = {
                    "id": author["id"],
                    "name": author.get("global_name") or author["username"],
                    "username": author["username"], "allowed": author["id"] in cfg.users,
                    "registered_as": persons.get(author["id"], {}).get("name")}
    show(list(people.values()))


def cmd_person(args):
    cfg = Config(setup=True)
    given = {key: " ".join(value.split()) for key in ("name", "relation", "record")
             if (value := getattr(args, key)) is not None}
    if not args.user_id:
        if given or args.remove:
            raise ConfigError("give the person's Discord ID; the people command lists them")
        show({"person_records": cfg.person_records, "persons": read_persons(cfg)})
        return
    if not (args.user_id.isascii() and args.user_id.isdigit()):
        raise ConfigError("the person must be given as a numeric Discord ID")
    for key in ("name", "relation"):
        if len(given.get(key, "")) > PERSON_LENGTH:
            raise ConfigError(f"the {key} is over {PERSON_LENGTH} characters")
    if given.get("record"):
        path = Path(given["record"]).expanduser()
        inside = any(pair == ("memory", "people") for pair in zip(path.parts, path.parts[1:]))
        if not path.is_absolute() or ".." in path.parts or not inside:
            raise ConfigError("the record must be a full path under Muse's memory/people")
        given["record"] = str(path)
    with Store(cfg.dir).lock("persons.lock"):
        persons = read_persons(cfg)
        if args.remove:
            status = "removed" if persons.pop(args.user_id, None) else "not_found"
        else:
            # An empty value takes that entry away.
            merged = {k: v for k, v in {**persons.get(args.user_id, {}), **given}.items() if v}
            if not merged.get("name"):
                raise ConfigError("give a --name")
            persons[args.user_id], status = merged, "saved"
        write_private(cfg.dir / "persons.json", json.dumps(persons, ensure_ascii=False))
    show({"status": status, "person": persons.get(args.user_id)})


def cmd_configure(args):
    cfg = Config(setup=True)
    channels, users = args.channel or cfg.channels, args.user or cfg.users
    if not all(x.isascii() and x.isdigit() for x in channels + users):
        raise ConfigError("channels and people must be given as numeric Discord IDs")
    if not channels:
        raise ConfigError("give at least one --channel; the discover command lists them")
    api = Discord(cfg)
    application = api.call("GET", "/applications/@me")
    owner = owner_of(application)["id"]
    users = list(dict.fromkeys([owner, *users]))
    for channel in channels:
        api.messages(channel, limit=1)
    flags = application.get("flags", 0)
    if args.message_content == "off" and flags & 1 << 18:
        raise ConfigError("turn the Message Content Intent off in Discord's Developer Portal; "
                          "for a verified bot it cannot be done from here")
    if args.message_content and (args.message_content == "on") != bool(flags & MESSAGE_CONTENT):
        api.call("PATCH", "/applications/@me", body={"flags": flags ^ 1 << 19})
    changes = {}
    for name in (*ABILITIES, "notes"):
        # No channels yet means a new install, which starts with talking only.
        value = getattr(args, name) or (None if cfg.channels else "off")
        if value:
            changes[name.upper()] = value
    changes |= {"ALLOWED_CHANNEL_IDS": ",".join(dict.fromkeys(channels)),
                "ALLOWED_USER_IDS": ",".join(users)}
    if args.trigger:
        changes["TRIGGER"] = args.trigger
    if args.person_records:
        changes["PERSON_RECORDS"] = args.person_records
    if args.share_memory:
        changes["SHARE_MEMORY"] = args.share_memory
    save_settings(changes)
    show({"status": "saved", "channels": len(set(channels)), "people": len(users)})


def cmd_forget_token(_args):
    """Versions up to 0.6 could keep the token in config.env. Drop it from there."""
    cfg = Config(setup=True)
    if not cfg.token:
        show({"status": "nothing_to_remove"})
        return
    cfg.token = ""
    first_call(Discord(cfg))  # secure storage must work first, or the bot would stop
    save_settings({"DISCORD_TOKEN": ""})
    show({"status": "removed"})


def cmd_check(args):
    cfg = Config()
    api = Discord(cfg)
    me = api.call("GET", "/users/@me")
    print(f"token: ok, bot {me['username']} ({me['id']})")
    if cfg.token:
        print("token storage: WARNING, plain text in config.env. Put the token in secure "
              "storage, then run the forget-token command")
    for channel in cfg.channels:
        # Without Read Message History, Discord returns an empty list, not an error.
        if api.messages(channel, limit=1):
            print(f"channel {channel}: readable")
        else:
            print(f"channel {channel}: WARNING, no messages visible. Unless the channel is "
                  "empty, give the bot the Read Message History permission")
        if args.send:
            api.call("POST", f"/channels/{channel}/messages",
                     body={"content": "接続テストです。", "allowed_mentions": {"parse": []}})
            print(f"channel {channel}: test message sent")
    for guild in api.call("GET", "/users/@me/guilds"):
        missing = missing_permissions(guild)
        print(f"server {guild['name']}: " + (
            "WARNING, missing permissions: " + ", ".join(missing) + ". Open the invite_link "
            "from the discover command again to add them" if missing else "permissions ok"))
    try:
        print(f"threads: ok, {len(api.threads(cfg.channels))} active")
    except (ConfigError, TemporaryError) as error:
        print(f"threads: WARNING, {error}")
    if cfg.abilities["receive_files"]:
        try:
            # A small public picture, only to see that downloads get through.
            host = api.base if api.base != API else "https://cdn.discordapp.com"
            api.fetch_part(host + "/embed/avatars/0.png")
            print("file downloads: reachable")
        except (ConfigError, TemporaryError) as error:
            print(f"file downloads: WARNING, {error}")
    intent = api.call("GET", "/applications/@me").get("flags", 0) & MESSAGE_CONTENT
    print("message content intent: " + ("on" if intent else "off"))
    print("share memory: " + (cfg.share_memory or "not chosen yet, so off"))
    for name, on in cfg.abilities.items():
        print(f"{name.replace('_', ' ')}: {'on' if on else 'off'}")
    print(f"notes: {cfg.notes}")
    print(f"person records: {cfg.person_records}, registered people: {len(read_persons(cfg))}")
    print(f"trigger: {cfg.trigger}, allowed users: {len(cfg.users)}")


def cmd_status(_args):
    state = Store(Config().dir).read()
    for item in state["pending"].values():
        item.pop("parts", None)
    print(json.dumps(state, indent=1))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)

    def add(name, run):
        command = commands.add_parser(name)
        command.set_defaults(run=run)
        return command

    add("discover", cmd_discover)
    add("people", cmd_people)
    configure = add("configure", cmd_configure)
    configure.add_argument("--channel", action="append", metavar="ID",
                           help="an allowed channel; repeat for more (replaces the list)")
    configure.add_argument("--user", action="append", metavar="ID",
                           help="an allowed person besides the owner; repeat (replaces the list)")
    configure.add_argument("--trigger", choices=("mention", "all"))
    configure.add_argument("--message-content", choices=("on", "off"),
                           help="the bot's Message Content Intent")
    configure.add_argument("--share-memory", choices=("on", "off"),
                           help="whether Muse may use a little of its memory in answers")
    configure.add_argument("--person-records", choices=("on", "off"),
                           help="whether Muse may look at its own record of a registered person")
    for name in ABILITIES:
        configure.add_argument("--" + name.replace("_", "-"), choices=("on", "off"),
                               help="whether Muse may do this when asked on Discord")
    configure.add_argument("--notes", choices=("on", "off"),
                           help="whether Muse keeps notes about the talk in each channel")
    add("forget-token", cmd_forget_token)
    add("check", cmd_check).add_argument("--send", action="store_true")
    add("poll", cmd_poll).add_argument("--dry-run", action="store_true")
    add("next", cmd_next).add_argument("--wait", type=int, default=0)
    reply = add("reply", cmd_reply)
    reply.add_argument("message_id")
    reply.add_argument("--file")
    reply.add_argument("--attach", action="append", default=[], metavar="PATH",
                       help="a file in the outbox folder; repeat for more")
    say = add("say", cmd_say)
    say.add_argument("message_id")
    say.add_argument("--file")
    download = add("download", cmd_download)
    download.add_argument("message_id")
    download.add_argument("--from", dest="source", metavar="ID",
                          help="take the files of this other message in the same place")
    react = add("react", cmd_react)
    react.add_argument("message_id")
    react.add_argument("emoji")
    edit = add("edit", cmd_edit)
    edit.add_argument("message_id")
    edit.add_argument("--file")
    add("delete", cmd_delete).add_argument("message_id")
    person = add("person", cmd_person)
    person.add_argument("user_id", nargs="?")
    person.add_argument("--name", help="what Muse may call the person in public")
    person.add_argument("--relation", help="to the owner, in a few words")
    person.add_argument("--record", metavar="PATH", help="Muse's own record of the person")
    person.add_argument("--remove", action="store_true")
    keep = add("remember", cmd_remember)
    keep.add_argument("message_id")
    keep.add_argument("--file")
    forget = add("forget", cmd_forget)
    forget.add_argument("message_id")
    forget.add_argument("note_id", type=int)
    notes = add("notes", cmd_notes).add_mutually_exclusive_group()
    notes.add_argument("--delete", type=int, action="append", metavar="NOTE")
    notes.add_argument("--clear", action="store_true")
    add("skip", cmd_skip).add_argument("message_id")
    add("status", cmd_status)
    args = parser.parse_args()
    try:
        args.run(args)
    except (ConfigError, TemporaryError, OSError, UnicodeDecodeError) as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
