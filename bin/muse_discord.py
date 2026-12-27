#!/usr/bin/env python3
"""muse-discord-hook: lets a Muse hook watch Discord and a Muse worker reply.

Python standard library only. Talks to the Discord REST API and nothing else.
Message text is never executed, and never written to the state file or to the
hook's output.

  discover              list the bot's owner, invite link, servers and channels
  people                list who has written lately in the allowed channels
  configure ...         save the allowed people and channels (see --help)
  import-token FILE     fallback: take the token from a file, then delete the file
  check [--send]        verify the config, the token and channel access
  poll [--dry-run]      used by bin/poll.sh; prints "kind<TAB>reason<TAB>json"
  next [--wait SEC]     used by the worker; prints the oldest unanswered message
  reply ID [--file F]   used by the worker; reads the reply from F or stdin
  skip ID               used by the worker; marks a message handled, no reply
  status                show the cursors and unanswered messages (no text)
"""
import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "0.2.1"
API = "https://discord.com/api/v10"
DISCORD_EPOCH_MS = 1420070400000
MAX_UNITS = 2000          # Discord's limit for one message
STARTUP_QUIET = 300       # after a wake, how long to wait before waking again
WORK_QUIET = 600          # after a worker takes a message
AFTER_REPLY_QUIET = 90    # after a reply, until the worker asks for the next one
MAX_WAKES = 4             # wakes per message before giving up on it
OUTAGE_ALERT = 900        # seconds of failed polls before telling the owner
MESSAGE_CONTENT = 1 << 18 | 1 << 19       # application flags; the second is for small bots
INVITE_PERMISSIONS = 1 << 10 | 1 << 11 | 1 << 16  # view channels, send, read history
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

        # Normally empty: the token is then in Muse's secure storage.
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

    def call(self, method, path, body=None, query=None, patience=10):
        """One API call. `patience` is the total seconds to wait on rate limits."""
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        headers = {
            "User-Agent": f"DiscordBot (https://example.com/muse-discord-hook, {VERSION})",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        while True:
            request = urllib.request.Request(url, data, headers, method=method)
            self.authorize(request)
            try:
                with self.opener.open(request, timeout=15) as response:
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

    def typing(self, channel):
        with contextlib.suppress(ConfigError, TemporaryError):
            self.call("POST", f"/channels/{channel}/typing", body={}, patience=0)


# ------------------------------------------------------------------- state

class Store:
    """state.json, shared by the hook and the worker under a file lock.

    cursors      channel -> newest message ID already looked at
    pending      message ID -> {channel, wakes, parts?, sent?}, unanswered
    quiet_until  the hook wakes nobody before this time: a worker is starting,
                 working, or waiting for a follow-up
    """

    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.dir = directory
        self.path = directory / "state.json"

    def read(self):
        state = {"cursors": {}, "pending": {}, "quiet_until": 0,
                 "failing_since": 0, "alerted": False}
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
    return cfg.trigger == "all" or any(u["id"] == bot_id for u in message.get("mentions", []))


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
        if not found:
            continue
        with store.edit() as state:
            # The hook and the worker can fetch the same message. Only the first
            # to get here is past the cursor, so it is queued once.
            seen = int(state["cursors"].get(channel, "0"))
            for message in sorted(found, key=lambda m: int(m["id"])):
                if int(message["id"]) > seen and wanted(cfg, bot_id, message):
                    state["pending"][message["id"]] = {"channel": channel, "wakes": 0}
            newest = max(int(m["id"]) for m in found)
            state["cursors"][channel] = str(max(seen, newest))
    if problem:
        raise problem


def oldest_first(pending):
    return sorted(pending, key=int)


# -------------------------------------------------------------------- hook

def poll_pass(cfg, api, store, bot_id, dry_run):
    """One check. Returns (reason, payload) to wake a worker, or None."""
    if dry_run:
        for channel in cfg.channels:
            api.messages(channel, limit=1)
        return None
    if store.read()["quiet_until"] > time.time():
        return None  # the worker does its own fetching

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
                if pending[message_id]["channel"] not in cfg.channels:
                    del pending[message_id]
                elif pending[message_id]["wakes"] >= MAX_WAKES:
                    given_up.append((message_id, pending.pop(message_id)))
                else:
                    pending[message_id]["wakes"] += 1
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

def readable(cfg, bot_id, message):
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
    text = message.get("content", "")
    for user in message.get("mentions", []):
        name = "you" if user["id"] == bot_id else user.get("global_name") or user["username"]
        text = re.sub(rf"<@!?{user['id']}>", lambda _, n=name: "@" + n, text)
    result["content"] = text
    if message.get("attachments"):
        result["attachments"] = [a["filename"] for a in message["attachments"]]
    return result


def take(cfg, api, store, bot_id):
    """The oldest unanswered message with recent conversation, or None."""
    while True:
        with store.edit() as state:
            ids = oldest_first(state["pending"])
            if not ids:
                return None
            message_id, channel = ids[0], state["pending"][ids[0]]["channel"]
            if channel not in cfg.channels:
                del state["pending"][message_id]
                continue
            state["quiet_until"] = time.time() + WORK_QUIET
        # "before" is exclusive, so +1 makes the wanted message the first result.
        recent = api.messages(channel, before=str(int(message_id) + 1), limit=cfg.context + 1)
        if recent and recent[0]["id"] == message_id:
            break
        with store.edit() as state:  # deleted before anyone read it
            state["pending"].pop(message_id, None)
    api.typing(channel)
    message = recent[0]
    result = {"status": "message", **readable(cfg, bot_id, message)}
    if message.get("referenced_message"):
        result["in_reply_to"] = readable(cfg, bot_id, message["referenced_message"])
    result["earlier_messages"] = [readable(cfg, bot_id, m) for m in reversed(recent[1:])]
    result["more_waiting"] = len(ids) - 1
    return result


def cmd_next(args):
    cfg = Config()
    api, store = Discord(cfg), Store(cfg.dir)
    bot_id = api.me()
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


def send_part(api, channel, message_id, index, text):
    body = {
        "content": text,
        "allowed_mentions": {"parse": [], "replied_user": False},
        "nonce": f"{message_id}-{index}"[:25],
        "enforce_nonce": True,
    }
    if index == 0:
        body["message_reference"] = {"message_id": message_id, "fail_if_not_exists": False}
    api.call("POST", f"/channels/{channel}/messages", body=body, patience=60)


def cmd_reply(args):
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8")
    else:
        text = sys.stdin.buffer.read().decode("utf-8")
    parts = split(text)
    if not parts:
        raise ConfigError("the reply is empty")
    cfg = Config()
    if (cfg.token and cfg.token in text) or "hsurr:" in text or re.search(TOKEN_SHAPE, text):
        raise ConfigError("the reply contains something shaped like a token; not sent")
    api, store = Discord(cfg), Store(cfg.dir)
    with store.lock("send.lock"):
        with store.edit() as state:
            item = state["pending"].get(args.message_id)
            if not item:
                print(json.dumps({"status": "already_handled"}))
                return
            if item["channel"] not in cfg.channels:
                raise ConfigError("that channel is no longer allowed")
            # An earlier try may have stopped halfway: finish that text, not this one.
            resuming = "parts" in item
            parts = item.setdefault("parts", parts)
            sent = item.setdefault("sent", 0)
            channel = item["channel"]
            state["quiet_until"] = time.time() + WORK_QUIET
        if resuming and sent < len(parts):
            # The last part may have arrived without being recorded.
            bot_id = api.me()
            for message in api.messages(channel, after=args.message_id, limit=100):
                if message["author"]["id"] == bot_id and message["content"].strip() == parts[sent]:
                    sent += 1
                    break
        for index in range(sent, len(parts)):
            send_part(api, channel, args.message_id, index, parts[index])
            with store.edit() as state:
                state["pending"][args.message_id]["sent"] = index + 1
        finish(store, args.message_id)
    print(json.dumps({"status": "sent", "parts": len(parts)}))


def finish(store, message_id):
    with store.edit() as state:
        found = state["pending"].pop(message_id, None)
        state["quiet_until"] = time.time() + AFTER_REPLY_QUIET
    return found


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


def cmd_discover(_args):
    api = Discord(Config(setup=True))
    try:
        application = api.call("GET", "/applications/@me")
    except RefusedToken:
        if api.token:
            raise
        # Discord wants "Bot TOKEN". The owner may have stored it with or without
        # the word Bot, which cannot be seen from here, so try the other form.
        api.add_bot = not api.add_bot
        application = api.call("GET", "/applications/@me")
        save_settings({"ADD_BOT_PREFIX": "1" if api.add_bot else "0"})
    servers = []
    for guild in api.call("GET", "/users/@me/guilds"):
        channels = api.call("GET", f"/guilds/{guild['id']}/channels")
        servers.append({"name": guild["name"], "text_channels": [
            {"id": c["id"], "name": c["name"]}
            for c in sorted(channels, key=lambda c: c.get("position", 0)) if c["type"] == 0]})
    show({
        "bot": application["name"],
        "owner": owner_of(application),
        "message_content_intent": bool(application.get("flags", 0) & MESSAGE_CONTENT),
        "invite_link": "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode({
            "client_id": application["id"], "scope": "bot",
            "permissions": INVITE_PERMISSIONS}),
        "servers": servers,
    })


def cmd_people(_args):
    cfg = Config(setup=True)
    if not cfg.channels:
        raise ConfigError("choose the channels first, with the configure command")
    api, people = Discord(cfg), {}
    for channel in cfg.channels:
        for message in api.messages(channel, limit=100):
            author = message["author"]
            if not author.get("bot") and not message.get("webhook_id"):
                people[author["id"]] = {
                    "id": author["id"],
                    "name": author.get("global_name") or author["username"],
                    "username": author["username"], "allowed": author["id"] in cfg.users}
    show(list(people.values()))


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
    if args.message_content and not flags & MESSAGE_CONTENT:
        api.call("PATCH", "/applications/@me", body={"flags": flags | 1 << 19})
    changes = {"ALLOWED_CHANNEL_IDS": ",".join(dict.fromkeys(channels)),
               "ALLOWED_USER_IDS": ",".join(users)}
    if args.trigger:
        changes["TRIGGER"] = args.trigger
    save_settings(changes)
    show({"status": "saved", "channels": len(set(channels)), "people": len(users)})


def cmd_import_token(args):
    path = Path(args.file)
    token = path.read_text(encoding="utf-8-sig").strip()
    token = re.sub(r"^Bot\s+", "", token)
    if not re.fullmatch(TOKEN_SHAPE, token):
        raise ConfigError("the file must hold a Discord bot token and nothing else; "
                          "nothing was saved")
    save_settings({"DISCORD_TOKEN": token})
    path.unlink()
    show({"status": "saved", "file": "deleted"})


def cmd_check(args):
    cfg = Config()
    api = Discord(cfg)
    me = api.call("GET", "/users/@me")
    print(f"token: ok, bot {me['username']} ({me['id']})")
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
    configure.add_argument("--message-content", action="store_true",
                           help="turn on the bot's Message Content Intent")
    add("import-token", cmd_import_token).add_argument("file")
    add("check", cmd_check).add_argument("--send", action="store_true")
    add("poll", cmd_poll).add_argument("--dry-run", action="store_true")
    add("next", cmd_next).add_argument("--wait", type=int, default=0)
    reply = add("reply", cmd_reply)
    reply.add_argument("message_id")
    reply.add_argument("--file")
    add("skip", cmd_skip).add_argument("message_id")
    add("status", cmd_status)
    args = parser.parse_args()
    try:
        args.run(args)
    except (ConfigError, TemporaryError, OSError, UnicodeDecodeError) as error:
        sys.exit(f"error: {error}")


if __name__ == "__main__":
    main()
