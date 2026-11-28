"""The bridge: Discord messages and slash commands -> Harness sessions, and Claude's answers back to Discord."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from typing import Any

import httpx

from . import fmt, layout
from .commands import HERR, MENU_MAX, CommandsMixin, Pending
from .decisions import Decisions
from .discord_api import DiscordError, Gateway, Rest
from .follow import (FOLLOW_GIVE_UP, FOLLOW_MAX_FAILS, FOLLOW_RESUME_MAX, FOLLOW_SAVE_EVERY, STATUS_EVERY,  # noqa: F401
                     Follower, FollowMixin)
from .harness import Harness, HarnessError
from .mirror import Mirror
from .prcards import PrCards
from .relay import DONE_COLOR, Relay, render
from .audit import Audit
from .store import Store
from .texts import T

log = logging.getLogger("harness_discord.bot")

VOICE_FLAG = 1 << 13          # IS_VOICE_MESSAGE
PENDING_TTL = 600
EID = re.compile(r"[0-9]{1,20}")
AB = re.compile(r"ab:(stop|regen):([\w-]{1,64})", re.ASCII)


class Bot(CommandsMixin, FollowMixin):
    def __init__(self, harness: Harness, rest: Rest, gw: Gateway, store: Store, settings: dict, lang: str, web_url: str):
        self.h, self.rest, self.gw, self.store, self.cfg = harness, rest, gw, store, settings
        self.lang = lang if lang in T else "en"
        self.web_url = web_url
        self.pending: dict[str, Pending] = {}
        self.followers: dict[str, Follower] = {}
        self.follow_end: dict[str, float] = {}                      # session -> when its last Discord turn ended (bell)
        self.msg_session: OrderedDict[str, str] = OrderedDict()     # bot message id -> session (DM replies)
        self.owner = settings["owner_id"]
        self.confirms: dict = {}                                    # token -> Confirm: actions waiting for a button click
        self.audit = Audit(store.path.parent / "audit.jsonl")
        self.dm_channel = store.data.get("dm_channel", "")
        self.lay: dict = store.data.setdefault("layout", {})
        self.locks: dict[str, asyncio.Lock] = {}                    # one per session: messages go to Harness in order
        self.sync_task: asyncio.Task | None = None
        self.sync_lock = asyncio.Lock()                             # one layout sync at a time (start, timer, page button)
        self.picking: set[str] = set()                              # topic menus being answered: a second click is ignored
        self.regen: set[str] = set()                                # sessions with a Regenerate in progress
        self.relay = Relay(self)
        self.relay_task: asyncio.Task | None = None
        self.approvals_task: asyncio.Task | None = None
        self.buttons_users = {str(self.owner)} | {str(x) for x in settings.get("button_users") or []}   # who may press our buttons
        self.decisions = Decisions(self)                            # Accord / Fusionner / Refuser: one-time tokens
        self.prcards = PrCards(self)
        self.decisions.handlers.update(self.prcards.handlers())
        self.prcards_task: asyncio.Task | None = None
        self.mirror = Mirror(self)
        self.emojis: dict[str, str] = {}                            # project -> emoji (thread names)
        self.forwarded: OrderedDict[str, str] = OrderedDict()       # Discord message id -> channel, for messages sent to Claude
        self.edit_marked: set[str] = set()                          # forwarded messages already marked as edited
        self.last_user: OrderedDict[str, str] = OrderedDict()       # session -> last text sent from Discord (Regenerate)
        self.answer_msg: dict[str, tuple[str, str]] = {}            # session -> (channel, message) carrying answer buttons

    def t(self, key: str, **kw: Any) -> str:
        s = T[self.lang].get(key) or T["en"][key]
        return s.format(**kw) if kw else s

    def err(self, e: Any) -> str:
        """What the user sees of a Harness failure: a short status/code only. The detail goes to the log."""
        log.warning("harness error: %s", e)
        if isinstance(e, HarnessError):
            short = f"{e.status} {e.code}" if e.status else e.code
        elif isinstance(e, str):
            short = e.replace(" ", "_")
        else:
            short = "unreachable"
        short = self.t("errc_" + short) if ("errc_" + short) in T[self.lang] else short
        return self.t("err", e=short)

    # --- startup -------------------------------------------------------------------------------------------

    async def on_ready(self) -> None:
        await self.register_commands()
        await self.sync_layout()
        self.resume_followers()
        if not self.sync_task:
            self.sync_task = asyncio.create_task(self._sync_loop())
        if not self.relay_task:
            self.relay_task = asyncio.create_task(self.relay.run())
        if not self.approvals_task:
            self.approvals_task = asyncio.create_task(self.relay.approvals.run())
        if not self.prcards_task:
            self.prcards_task = asyncio.create_task(self.prcards.run())
        log.info("ready: commands registered, owner %s, %d project channels", self.owner, len(self.lay.get("projects", {})))

    async def register_commands(self) -> None:
        """Register the slash commands, only when their definition changed (Discord limits command creations per day)."""
        cmds = await self.commands()
        digest = hashlib.sha256(json.dumps(cmds, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if self.store.data.get("commands_hash") == digest:
            return
        await self.rest.register_commands(self.gw.app_id, cmds)
        self.store.data["commands_hash"] = digest
        self.store.save()

    async def _sync_loop(self) -> None:
        while True:
            await asyncio.sleep(600)
            try:
                await self.sync_layout()
            except Exception:  # noqa: BLE001
                log.exception("layout sync")

    async def sync_layout(self) -> None:
        async with self.sync_lock:
            await self._sync_layout()
            for k in [k for k, lk in self.locks.items() if not lk.locked()]:      # idle per-session locks
                del self.locks[k]

    async def _sync_layout(self) -> None:
        guild = await layout.pick_guild(self.rest, self.cfg.get("guild_id", ""))
        if not guild:
            log.warning("the bot is in several servers: set guild_id in config.json")
            return
        projects = [{"name": p["name"], "emoji": p.get("emoji") or ""} for p in await self.h.tree()]
        self.emojis.update({p["name"]: p["emoji"] for p in projects})
        await layout.ensure(self.rest, self.lay, guild, self.owner, self.gw.user_id, projects, self.lang,
                            state_lost=self.store.damaged, project_channels=self.cfg.get("project_channels", True))
        self.store.damaged = False
        await layout.slow_alerts(self.rest, self.lay)
        self.store.save()
        await self.mirror.sync()

    def project_of(self, channel: str) -> str:
        for name, cid in self.lay.get("projects", {}).items():
            if cid == str(channel):
                return name
        return ""

    async def dispatch(self, name: str, d: dict) -> None:
        if name == "MESSAGE_CREATE":
            await self.on_message(d)
        elif name == "MESSAGE_UPDATE":
            await self.on_message_update(d)
        elif name == "INTERACTION_CREATE":
            await self.on_interaction(d)
        elif name in ("THREAD_DELETE", "CHANNEL_DELETE"):
            sid = self.store.session_of_channel(d.get("id", ""))
            if sid:
                self.store.unlink(sid)                       # the session stays; it gets a new thread when used again
            for info in self.relay.st["agents"].values():
                if info.get("thread") and info["thread"] == str(d.get("id", "")):
                    info["thread"] = ""                      # an agent gets a new thread with its next result
                    self.store.save()

    # --- topics ---------------------------------------------------------------------------------------------

    async def topics(self) -> list[dict]:
        out = []
        for p in await self.h.tree():
            self.emojis[p["name"]] = p.get("emoji") or ""
            for tp in p.get("topics", []):
                out.append({"path": tp["path"], "project": p["name"], "name": tp["name"], "emoji": p.get("emoji") or "",
                            "desc": tp.get("description") or "", "running": tp.get("running", 0), "n": tp.get("session_count", 0)})
        out.sort(key=lambda x: (-x["running"], -x["n"], x["path"]))
        return out

    def menu(self, pid: str, topics: list[dict], projects: bool = False, cont: str = "") -> list[dict]:
        rows: list[dict] = []
        if projects:
            names = sorted({x["project"] for x in topics}, key=str.lower)[:25]
            opts = [{"label": n[:100], "value": f"p:{n}"[:100]} for n in names]
            rows.append({"type": 1, "components": [{"type": 3, "custom_id": f"pick:{pid}", "placeholder": self.t("pick_project_ph"), "options": opts}]})
        else:
            opts = []
            for x in [x for x in topics if len(x["path"]) <= 100][:25]:        # a select value holds 100 characters
                o = {"label": f"{x['project']}/{x['name']}"[:100], "value": x["path"][:100]}
                if x["desc"]:
                    o["description"] = fmt.clip(x["desc"], 100)
                opts.append(o)
            rows.append({"type": 1, "components": [{"type": 3, "custom_id": f"pick:{pid}", "placeholder": self.t("pick_ph"), "options": opts}]})
        if cont:
            rows.insert(0, {"type": 1, "components": [{"type": 2, "style": 1, "label": fmt.clip(self.t("cont", title=cont), 80), "custom_id": f"cont:{pid}"}]})
        return rows

    def where(self, topics: list[dict], projects: bool = False) -> str:
        n = len({x["project"] for x in topics}) if projects else len(topics)
        return self.t("where") + (" " + self.t("menu_cut", n=MENU_MAX) if n > MENU_MAX else "")

    # --- incoming messages ---------------------------------------------------------------------------------

    async def ingest_n8n(self, m: dict) -> bool:
        """An n8n error posted by the configured webhook in the configured channel: one feed event, never a command."""
        c = self.cfg.get("n8n_errors") or {}
        if not (c.get("channel") and c.get("webhook")):
            return False
        if m.get("channel_id") != str(c["channel"]) or m.get("webhook_id") != str(c["webhook"]):
            return False
        e = (m.get("embeds") or [{}])[0]
        fields = {f.get("name", ""): f.get("value", "") for f in e.get("fields") or []}
        clean = lambda v: re.sub(r"[`*_]", "", str(v or "")).strip()
        wf = clean(next((v for k, v in fields.items() if "Workflow" in k and "ID" not in k), "")) or "workflow inconnu"
        wf = re.sub(r"\]\(.*", "", wf).lstrip("[")
        wid = clean(next((v for k, v in fields.items() if "Workflow ID" in k), ""))
        err = clean(next((v for k, v in fields.items() if "Erreur" in k and "Description" not in k), "")) or "erreur inconnue"
        node = clean(next((v for k, v in fields.items() if "Nœud" in k), ""))
        body = (f"{node}\n" if node else "") + err
        ev = {"title": f"n8n : {wf}"[:120], "body": body[:500], "level": "error", "source": "n8n",
              "dedupe": f"n8n:{wid or wf}:{err[:80]}", "group": f"n8n:{wid or wf}"}
        try:
            await self.h.request("POST", "/api/feed", json=ev)
        except Exception as ex:  # noqa: BLE001
            log.warning("n8n error: could not post to the feed (%s)", ex)
        return True

    async def on_message(self, m: dict) -> None:
        if await self.ingest_n8n(m):
            return
        a = m.get("author") or {}
        if a.get("bot") or a.get("id") != self.owner:
            return
        ch, in_dm = m["channel_id"], not m.get("guild_id")
        if m.get("type") not in (0, 19):                      # default message or reply only
            return
        sid = self.store.session_of_channel(ch)
        if sid:
            return await self.forward(sid, m, ch)
        agent = self.relay.agent_of_thread(ch)
        if agent:
            try:
                await self.relay.run_agent(agent, (m.get("content") or "").strip())
                self.done("agent.run", agent.replace("projects/", "", 1).replace("/topics/", "/").replace("/agents/", "/"))
                await self.rest.react(ch, m["id"], "✅")
            except HERR as e:
                await self.rest.send(ch, self.err(e))
            return
        if in_dm:
            self.dm_channel = ch
            ref = (m.get("message_reference") or {}).get("message_id")
            sid = self.msg_session.get(ref or "")
            if sid and not sid.startswith("agent:"):
                return await self.forward(sid, m, ch)
            return await self.ask_topic(m, ch, in_dm=True)
        if self.project_of(ch):
            return await self.ask_topic(m, ch, in_dm=False)
        try:                                                  # a thread made by hand under a project channel
            info = await self.rest.channel(ch)
        except DiscordError:
            return
        if info.get("type") in (11, 12) and self.project_of(info.get("parent_id", "")):
            await self.ask_topic(m, ch, in_dm=False, thread=ch)

    async def ask_topic(self, m: dict, channel: str, in_dm: bool, thread: str = "") -> None:
        pid = secrets.token_hex(4)
        self.purge()
        project = self.project_of(channel)
        parent = ""
        if thread:
            try:
                parent = (await self.rest.channel(thread)).get("parent_id", "")
                project = self.project_of(parent)
            except DiscordError:
                pass
        text, files = self.incoming(m)
        p = self.pending[pid] = Pending(text=text, files=files, channel=channel,
                                        message=m["id"], in_dm=in_dm, thread=thread, parent=parent, project=project)
        only = [x for x in await self.topics() if x["project"] == project] if project else []
        if len(only) == 1:                                      # one topic in that project: no question
            del self.pending[pid]
            return await self.start(p, only[0]["path"])
        await self.send_menu(pid, channel, m["id"])

    async def send_menu(self, pid: str, channel: str, reply_to: str | None) -> None:
        p = self.pending[pid]
        topics = [x for x in await self.topics() if not p.project or x["project"] == p.project]
        cont = ""
        if p.in_dm and self.store.data.get("dm_current"):
            try:
                cont = (await self.h.session(self.store.data["dm_current"]))["title"] or "…"
            except HERR:
                cont = ""
        if not topics:
            self.pending.pop(pid, None)
            return await self.rest.send(channel, self.t("no_topic"), reply_to=reply_to)
        comps = self.menu(pid, topics, projects=len(topics) > 25, cont=cont)
        await self.rest.send(channel, self.where(topics, len(topics) > 25), components=comps, reply_to=reply_to)

    def purge(self) -> None:
        now = time.time()
        for k in [k for k, v in self.pending.items() if now - v.at > PENDING_TTL]:
            del self.pending[k]

    # --- attachments -------------------------------------------------------------------------------------------

    async def ingest(self, path: str, files: list[dict], channel: str) -> tuple[list[str], str | None]:
        """Download Discord attachments and hand them to Harness: (file paths, voice path)."""
        paths: list[str] = []
        voice: str | None = None
        for f in files:
            try:
                if f.get("size", 0) > 25 * 1024 * 1024:
                    raise DiscordError(413, "too large")
                data = await self.rest.download(f["url"])
                up = await self.h.upload(path, f.get("filename", "file"), data, f.get("content_type") or "application/octet-stream")
            except (DiscordError, httpx.HTTPError, HarnessError):
                await self.rest.send(channel, self.t("toolong", name=f.get("filename", "?")))
                continue
            if (f.get("flags", 0) & VOICE_FLAG) and voice is None:
                voice = up
            else:
                paths.append(up)
        return paths, voice

    # --- starting and continuing sessions ----------------------------------------------------------------------

    async def start(self, p: Pending, path: str) -> bool:
        """Create the session and follow it. False when it could not be started."""
        mark = (p.channel, p.message) if p.message else None
        await self.react_state(mark, "", "⏳")
        try:
            files, voice = await self.ingest(path, p.files, p.channel)
            s = await self.h.create_session(path, message=p.text, attachments=files, voice=voice, title=p.title)
        except HERR as e:
            await self.react_state(mark, "⏳", "❌")
            await self.rest.send(p.channel, self.err(e))
            return False
        self.done("session.new", path)
        self.note_forwarded(p.message, p.channel)
        if p.text:
            self.last_user[s["id"]] = p.text
        sid = s["id"]
        out = p.channel
        ok = True
        if not p.in_dm:
            if p.thread:
                out = p.thread
                self.store.link(sid, out, path, parent=p.parent or p.channel)
            else:
                try:
                    th = await self.rest.start_thread(p.channel, self.thread_name(path, s.get("title") or self.t("working"), p.channel), p.message or None)
                except DiscordError as e:                 # the session exists in Harness: answer in the channel, tell the user
                    log.warning("thread for session %s: %s", sid, e)
                    ok = False
                    await self.rest.send(p.channel, self.t("start_failed"))
                else:
                    out = th["id"]
                    self.store.link(sid, out, path, parent=p.channel)
        else:
            self.store.set_dm(sid, p.channel)
        if p.text or files or voice:
            await self.follow(sid, out, 0, 1, mark=mark)
        else:
            await self.react_state(mark, "⏳", "")
        if not (p.text or files or voice) and ok:
            await self.rest.send(out, self.t("started", path=path.split("projects/", 1)[-1].replace("/topics/", "/")))
        return ok

    def thread_name(self, path: str, title: str, parent: str = "") -> str:
        """`topic · title` inside the project's own channel (the channel already says the project);
        `<emoji> project/topic · title` in any other channel (#general, #agents…), where the project is not obvious."""
        project = path.split("/")[1] if path.startswith("projects/") else ""
        topic = path.split("/topics/", 1)[-1]
        if parent and project and self.lay.get("projects", {}).get(project) == parent:
            return f"{topic} · {title}"[:100]
        emoji = self.emojis.get(project, "")
        label = f"{project}/{topic}" if project and "/" not in topic else topic
        return f"{emoji + ' ' if emoji else ''}{label} · {title}"[:100]

    def incoming(self, m: dict) -> tuple[str, list[dict]]:
        """Text and attachments of a Discord message, forwarded messages (snapshots) included, marked [Forwarded]."""
        text = (m.get("content") or "").strip()
        files = list(m.get("attachments") or [])
        for snap in m.get("message_snapshots") or []:
            inner = snap.get("message") if isinstance(snap, dict) else None
            if not isinstance(inner, dict):
                continue
            body = (inner.get("content") or "").strip()
            if body:
                quoted = "\n".join("> " + ln for ln in fmt.clip(body, 2000).splitlines())
                text = (text + "\n\n" if text else "") + f"{self.t('forwarded')}\n{quoted}"
            files += list(inner.get("attachments") or [])
        return text, files

    def third_party(self, m: dict) -> str:
        """A line marking a message written by someone else as data (empty for the owner's own messages)."""
        a = m.get("author") or {}
        if str(a.get("id", "")) == self.owner:
            return ""
        name = " ".join(str(a.get("global_name") or a.get("username") or "?").split())[:40]
        return self.t("third_party", name=name) + "\n"

    def note_forwarded(self, mid: str, channel: str) -> None:
        if not mid:
            return
        self.forwarded[mid] = channel
        while len(self.forwarded) > 500:
            self.edit_marked.discard(self.forwarded.popitem(last=False)[0])

    async def forward(self, sid: str, m: dict, channel: str) -> None:
        async with self.locks.setdefault(sid, asyncio.Lock()):       # two quick messages keep their order
            await self._forward(sid, m, channel)

    async def _forward(self, sid: str, m: dict, channel: str) -> None:
        mark = (channel, m["id"]) if m.get("id") else None
        await self.react_state(mark, "", "⏳")
        try:
            s = await self.h.session(sid)
        except HERR as e:
            await self.react_state(mark, "⏳", "❌")
            if isinstance(e, HarnessError) and e.status == 404:
                self.store.unlink(sid)
                return await self.rest.send(channel, self.t("gone"))
            return await self.rest.send(channel, self.err(e))
        if s.get("archived"):
            await self.react_state(mark, "⏳", "❌")
            return await self.rest.send(channel, self.t("archived_s"))
        try:
            offset = await self.h.tail(sid) if sid not in self.followers else self.followers[sid].offset
            text, atts = self.incoming(m)
            files, voice = await self.ingest(s["path"], atts, channel)
            ref = m.get("referenced_message")
            if ref and ref.get("content") and not (ref.get("author") or {}).get("bot"):
                text = f"{self.third_party(ref)}> {fmt.clip(ref['content'], 400)}\n\n{text}"
            if not text and not files and not voice:
                return await self.react_state(mark, "⏳", "")
            await self.h.send(sid, text or ("(voice)" if voice else "(file)"), attachments=files, voice=voice)
        except HERR as e:
            await self.react_state(mark, "⏳", "❌")
            return await self.rest.send(channel, self.err(e))
        self.last_user[sid] = text
        while len(self.last_user) > 200:
            self.last_user.popitem(last=False)
        self.note_forwarded(m.get("id", ""), channel)
        await self.follow(sid, channel, offset, 1, mark=mark)

    # --- interactions (menus, buttons, slash commands) -----------------------------------------------------------

    async def on_message_update(self, d: dict) -> None:
        """The owner edits a message already handed to Claude: it is not sent again. A reaction says so (an edit has
        no interaction to answer with), once per message."""
        mid = str(d.get("id", ""))
        if (d.get("author") or {}).get("id") != self.owner or mid not in self.forwarded or not d.get("edited_timestamp"):
            return
        if mid in self.edit_marked:
            return
        self.edit_marked.add(mid)
        log.info("message %s edited after it was sent to Claude: the edit is not sent again", mid)
        if self.cfg.get("reactions", True):
            await self.rest.react(self.forwarded[mid], mid, "✏️")

    async def on_interaction(self, i: dict) -> None:
        """Every click and command goes through here: whatever fails, the user gets a short answer instead of a message
        stuck on "thinking"."""
        try:
            await self._on_interaction(i)
        except Exception:  # noqa: BLE001
            log.exception("interaction %s", (i.get("data") or {}).get("name") or (i.get("data") or {}).get("custom_id"))
            if i.get("type") == 4:
                return
            text = self.err("error")
            try:
                await self.rest.respond(i, 4, text, ephemeral=True)
            except DiscordError:                                 # already acknowledged: edit the pending answer
                try:
                    await self.rest.followup(i, self.gw.app_id, text, ephemeral=True)
                except DiscordError:
                    pass

    async def _on_interaction(self, i: dict) -> None:
        user = (i.get("member") or {}).get("user") or i.get("user") or {}
        if i["type"] == 4:                                     # autocomplete: choices of the owner only
            return await self.on_autocomplete(i, user.get("id") == self.owner)
        cid = str((i.get("data") or {}).get("custom_id") or "")
        if i["type"] in (3, 5) and cid.startswith(("ap:", "dc:", "apm:")):     # our buttons: owner + button_users only
            if str(user.get("id")) not in self.buttons_users:
                self.audit.log("bouton", cid.split(":")[0], f"refus : {user.get('id', '?')}")   # silent: no answer to a stranger
                return await self.rest.respond(i, 6)
        elif user.get("id") != self.owner:
            return await self.rest.respond(i, 4, self.t("not_allowed"), ephemeral=True)
        if i["type"] == 3:
            return await self.on_component(i)
        if i["type"] == 2:
            return await self.on_command(i)
        if i["type"] == 5:                                     # a form (modal) was submitted
            return await self.on_modal(i)

    async def on_component(self, i: dict) -> None:
        kind, _, pid = i["data"]["custom_id"].partition(":")
        if kind == "ap":                                       # a tool-call approval: Allow / Deny / Always / reason
            return await self.relay.approvals.on_component(i)
        if kind == "dc":                                       # a one-time action button (merge / refuse a PR)
            return await self.decisions.on_component(i)
        if await self.on_tool_component(i, kind):
            return
        p = self.pending.get(pid)
        app = self.gw.app_id
        if kind in ("pick", "cont") and not p:
            return await self.rest.respond(i, 7, self.t("expired"), components=[])
        if kind == "cont":
            sid = self.store.data.get("dm_current")
            self.pending.pop(pid, None)
            await self.rest.respond(i, 7, "↩", components=[])
            return await self.forward_pending(sid, p)
        if kind == "pick":
            if pid in self.picking:
                return await self.rest.respond(i, 6)                       # a second click while the first is handled
            self.picking.add(pid)
            try:
                return await self._pick(i, p, pid)
            finally:
                self.picking.discard(pid)
        if kind == "fa":                                       # a feed alert button: Allow / Deny / Seen...
            parts = i["data"]["custom_id"].split(":", 2)
            if len(parts) != 3 or not EID.fullmatch(parts[1]):
                return await self.rest.respond(i, 4, self.t("expired"), ephemeral=True)
            _, eid, action = parts
            await self.rest.respond(i, 6)                           # acknowledge now, the click may take a while
            if self.button_style(i) == 4 and action not in ("seen", "open"):      # a "danger" button asks again
                return await self.ask(i, "feed_act", {"eid": eid, "action": action, "target": f"{eid}:{action}"},
                                      self.t("fa_ask", action=fmt.clip(action, 40)), follow=True)
            try:
                e = await self.relay.act(int(eid), action)
            except HERR as err:
                return await self.rest.followup(i, app, self.err(err), ephemeral=True)
            embed, comps = render(e, self.web_url, self.lang)
            if action == "seen" and not e.get("resolved"):          # "seen" does not resolve the event: show it as done here
                embed["color"] = DONE_COLOR
                embed["fields"] = [{"name": "✓", "value": self.t("seen")}]
                comps = []
            return await self.rest.edit_original(i, app, "", components=comps, embeds=[embed])
        if kind == "ab":                                       # buttons under an answer: Stop / Regenerate
            return await self.on_answer_button(i)
        if kind == "sess":                                     # a session chosen in /sessions
            sid = i["data"]["values"][0]
            await self.rest.respond(i, 7, self.t("sessions_pick"), components=[])
            if not isinstance(sid, str) or not re.fullmatch(r"[\w-]{1,64}", sid, re.ASCII):
                return await self.rest.followup(i, app, self.t("expired"), ephemeral=True)
            say = lambda s: self.rest.followup(i, app, s, ephemeral=True)    # noqa: E731
            return await self.open_session(sid, i["channel_id"], not i.get("guild_id"), say)

    async def _pick(self, i: dict, p: Pending, pid: str) -> None:
        app = self.gw.app_id
        await self.rest.respond(i, 7, "⏳", components=[])            # answer first: listing topics may take a moment
        try:
            v = i["data"]["values"][0]
            topics = await self.topics()
            if v.startswith("p:"):
                only = [x for x in topics if x["project"] == v[2:]]
                return await self.rest.edit_original(i, app, self.where(only), components=self.menu(pid, only))
            if v not in {x["path"] for x in topics}:                  # only a topic that really exists
                return await self.rest.edit_original(i, app, self.t("expired"), components=[])
            self.pending.pop(pid, None)
            label = v.split("projects/", 1)[-1].replace("/topics/", "/")
            await self.rest.edit_original(i, app, f"✅ {label}", components=[])
        except HERR as e:
            return await self.rest.edit_original(i, app, self.err(e), components=[])
        await self.start(p, v)

    @staticmethod
    def button_style(i: dict) -> int | None:
        """Style of the button that was clicked (read from the message it sits on)."""
        cid = i["data"].get("custom_id")
        for row in (i.get("message") or {}).get("components") or []:
            for c in row.get("components") or []:
                if c.get("custom_id") == cid:
                    return c.get("style")
        return None

    async def on_answer_button(self, i: dict) -> None:
        m = AB.fullmatch(i["data"]["custom_id"])
        if not m:
            return await self.rest.respond(i, 4, self.t("expired"), ephemeral=True)
        action, sid = m[1], m[2]
        app = self.gw.app_id
        await self.rest.respond(i, 6)                           # acknowledge: the message itself changes below
        say = lambda text: self.rest.followup(i, app, text, ephemeral=True)    # noqa: E731
        mid = (i.get("message") or {}).get("id", "")
        try:
            if action == "stop":
                s = await self.h.session(sid)
                if s.get("state") != "running" and not s.get("queue"):
                    return await say(self.t("stop_none"))
                await self.h.stop(sid)
                f = self.followers.get(sid)
                if f:
                    f.expect = 0
                return await say(self.t("stopped"))
            text = self.last_user.get(sid, "")
            if not text:
                return await say(self.t("regen_none"))
            if sid in self.regen:                                # a second click would send the prompt twice
                return await say(self.t("regen_ok"))
            self.regen.add(sid)
            try:
                if self.answer_msg.get(sid, ("", ""))[1] == mid:
                    await self.clear_buttons(sid)
                await self.forward(sid, {"id": "", "content": text, "attachments": []}, i["channel_id"])
            finally:
                self.regen.discard(sid)
            await say(self.t("regen_ok"))
        except HERR as e:
            await say(self.err(e))
        except DiscordError as e:
            log.warning("answer button %s: %s", action, e)

    async def forward_pending(self, sid: str, p: Pending) -> None:
        fake = {"id": p.message, "content": p.text, "attachments": p.files}
        await self.forward(sid, fake, p.channel)

    def current_session(self, i: dict) -> str | None:
        return self.store.session_of_channel(i["channel_id"]) or (self.store.data.get("dm_current") if not i.get("guild_id") else None)
