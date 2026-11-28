"""Harness -> Discord: the notifications feed (alerts, approvals, job reports...) and the results of agents."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from . import __version__, config

from . import fmt
from .bell import Bell
from .dashboard import Dashboard, web_link
from .approvals import RID, Approvals
from .notifier import Notifier
from .discord_api import DiscordError
from .layout import private, slug
from .harness import HarnessError, seg

log = logging.getLogger("harness_discord.relay")

SAFE_ID = re.compile(r"[\w-]{1,32}")
LEVEL = {"info": "ℹ️", "success": "✅", "warning": "⚠️", "error": "🛑"}
STYLE = {"primary": 1, "default": 2, "danger": 4}
QUIET = ("info", "success")
MAX_TRIES = 3              # a feed event whose posting keeps failing for a transient reason is skipped after that many ticks
MAX_PARTS = 5              # an agent result longer than that many Discord messages is cut


def route(e: dict) -> str:
    """Which channel (key of the layout) an event goes to."""
    if e.get("agent") or e.get("source") == "agents":
        return "agents"
    if e.get("source") == "crons":
        return "crons"
    if e.get("source") in ("security", "system", "health", "backup", "telegram") or e.get("actions"):
        return "alerts"
    if e.get("source") == "infra" and e.get("level") == "error":          # "Down: <site>" : un problème serveur
        return "alerts"
    return "notifications"


COLOR = {"info": 0x5865F2, "success": 0x57F287, "warning": 0xFEE75C, "error": 0xED4245}
DONE_COLOR = 0x95A5A6


# Textes en anglais que Harness lui-même publie dans le flux (système) : traduits côté pont quand la langue est le français.
_FR_RULES = [
    (r"(\d+) % of today's budget used", r"\1 % du budget du jour utilisé"),
    (r"Daily budget reached", "Budget du jour atteint"),
    (r"Runs again", "Reprise des exécutions"),
    (r"([\d.]+) \$ spent today for a budget of ([\d.]+) \$ \(Settings -> Usage\)\. Once it is reached, scheduled jobs and agents wait for tomorrow\.",
     r"\1 $ dépensés aujourd'hui pour un budget de \2 $ (Réglages -> Usage). Une fois atteint, les tâches planifiées et les agents attendent demain."),
    (r"([\d.]+) \$ spent today for a budget of ([\d.]+) \$\. Scheduled jobs and agents wait for tomorrow; your own messages still run\. Raise the budget in Settings -> Usage to let them run today\.",
     r"\1 $ dépensés aujourd'hui pour un budget de \2 $. Les tâches planifiées et les agents attendent demain ; vos messages passent toujours. Augmentez le budget dans Réglages -> Usage pour les relancer aujourd'hui."),
    (r"(.+) is waiting for your OK", r"\1 attend votre accord"),
    (r"Agents cannot run in their sandbox", "Les agents ne peuvent pas s'exécuter dans leur bac à sable"),
    (r"(.+): agent\.json cannot be read", r"\1 : agent.json illisible"),
    (r"(.+): a trigger lost its webhook", r"\1 : un déclencheur a perdu son webhook"),
    (r"Test event(.*)", r"Événement de test\1"),
    (r"Test from (.+)", r"Test depuis \1"),
    (r"A test sent from the agent page: check that the agent starts and answers\.",
     "Test envoyé depuis la page de l'agent : vérifiez qu'il démarre et répond."),
    (r"If you can read this, the source works\.", "Si vous lisez ceci, la source fonctionne."),
    (r"(\d+) dependency\(ies\) with a known vulnerability", r"\1 dépendance(s) avec une faille connue"),
    (r"Open", "Ouvrir"), (r"Approve", "Approuver"), (r"Deny", "Refuser"), (r"Dismiss", "Ignorer"),
]


def fr(s: Any) -> str:
    s = str(s or "")
    for pat, rep in _FR_RULES:
        if re.fullmatch(pat, s.strip()):
            return re.sub(pat, rep, s.strip())
    return s


def render(e: dict, web_url: str, lang: str = "en") -> tuple[dict, list[dict]]:
    """A feed event as a Discord embed (colour = level) plus its action buttons."""
    if lang == "fr":
        e = {**e, "title": fr(e.get("title")), "body": fr(e.get("body")), "resolution": fr(e.get("resolution")) if e.get("resolution") else e.get("resolution"),
             "actions": [{**a, "label": fr(a.get("label"))} if isinstance(a, dict) and a.get("label") else a for a in e.get("actions") or []]}
    done = bool(e.get("resolved"))
    embed: dict = {"title": f"{LEVEL.get(e.get('level'), 'ℹ️')} {fmt.clip(str(e.get('title') or ''), 240)}",
                   "color": DONE_COLOR if done else COLOR.get(e.get("level"), COLOR["info"])}
    body = (e.get("body") or "").strip()
    if body:
        embed["description"] = fmt.clip_block(body, 3500)
    if done:
        embed["fields"] = [{"name": "✓", "value": fmt.clip(e.get("resolution") or "✓", 500)}]
    foot = str(e.get("agent") or e.get("source") or "").split("/")[-1]
    count = e.get("count")
    if isinstance(count, int) and count > 1:
        foot += f" · ×{count}"
    if foot.strip(" ·"):
        embed["footer"] = {"text": foot[:200]}
    if isinstance(e.get("at"), (int, float)) and e["at"] > 1e9:
        embed["timestamp"] = datetime.fromtimestamp(e["at"], timezone.utc).isoformat()
    buttons, seen = [], set()
    for a in e.get("actions") or []:
        if not isinstance(a, dict) or not SAFE_ID.fullmatch(str(a.get("id", ""))) or a["id"] in seen:
            continue                                                # an invalid or duplicate custom_id makes Discord refuse the whole message
        label = str(a.get("label") or a["id"]).strip()[:80] or str(a["id"])
        if a["id"] == "open":
            url = e.get("url") or ""
            url = web_url + url if url.startswith("/") else url
            if web_url.startswith(("http://", "https://")) and url.startswith(web_url + "/") and len(url) <= 512:   # only links into Harness itself
                seen.add(a["id"])
                buttons.append({"type": 2, "style": 5, "label": label, "url": url})
            continue
        if not re.fullmatch(r"[0-9]{1,20}", str(e.get("id", ""))):   # the click handler only accepts numeric event ids
            continue
        seen.add(a["id"])
        buttons.append({"type": 2, "style": STYLE.get(a.get("style"), 2), "label": label,
                        "custom_id": f"fa:{e['id']}:{a['id']}"})
    comps = [{"type": 1, "components": buttons[:5]}] if buttons else []
    return embed, comps


def agent_embed(part: str, ok: bool, agent: str, n: int, total: int, m: dict) -> dict:
    """One part of an agent result: green/red, the agent as author (first part), cost and part number in the footer."""
    embed: dict = {"description": part, "color": COLOR["success"] if ok else COLOR["error"]}
    if n == 0:
        embed["author"] = {"name": fmt.clip(f"{'✅' if ok else '🛑'} {agent}", 250)}
    foot = []
    if total > 1:
        foot.append(f"{n + 1}/{total}")
    cost = m.get("cost")
    if n == total - 1 and isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
        foot.append(f"{cost:.2f} $")
    if foot:
        embed["footer"] = {"text": " · ".join(foot)}
    if n == total - 1 and isinstance(m.get("at"), (int, float)) and m["at"] > 1e9:
        embed["timestamp"] = datetime.fromtimestamp(m["at"], timezone.utc).isoformat()
    return embed


class Relay:
    def __init__(self, bot: Any):
        self.bot = bot
        self.n = 0
        self.tries: dict[Any, int] = {}
        self.dup: set[str] = set()
        self.bell = Bell(bot)
        self.dashboard = Dashboard(bot, self)
        self.notifier = Notifier(bot)
        self.approvals = Approvals(bot)
        self._sessions: tuple[float, list] = (0.0, [])
        self.presence_at = 0.0
        self.presence_n: int | None = None

    @property
    def st(self) -> dict:
        return self.bot.store.data.setdefault("relay", {"feed_last": None, "posted": {}, "agents": {}})

    async def run(self) -> None:
        await self.bot.gw.ready.wait()
        while True:
            await self.tick()
            await asyncio.sleep(10)

    async def tick(self) -> None:
        """One pass. Each part is isolated: a failure in one never blocks the others."""
        async def feed() -> None:
            self.reload()
            await self.flags()
            if self.bot.cfg.get("relay_feed", True):
                await self.feed()

        async def bell() -> None:
            if self.bot.cfg.get("relay_bell", True):
                await self.bell.poll()

        async def agents() -> None:
            if self.n % 3 == 0 and self.bot.cfg.get("relay_agents", True):
                await self.agents()

        for name, part in (("feed", feed), ("bell", bell), ("agents", agents), ("presence", self.presence),
                           ("dashboard", self.dashboard.tick), ("notifier", self.notifier.tick)):
            try:
                await part()
            except (HarnessError, DiscordError) as e:
                log.warning("relay %s: %s", name, e)
            except httpx.HTTPError as e:                      # Harness down or restarting: one short line, no traceback
                log.warning("relay %s: Harness unreachable (%s)", name, type(e).__name__)
            except Exception:  # noqa: BLE001
                log.exception("relay %s", name)
        if self.n % 3 == 0:
            try:
                self.write_status()
            except Exception:  # noqa: BLE001
                log.exception("relay status")
        self.n += 1

    async def sessions_cached(self, max_age: float = 30) -> list[dict]:
        """GET /api/sessions, shared by the presence and the dashboard (at most one call per `max_age` seconds)."""
        at, items = self._sessions
        if time.time() - at >= max_age:
            items = await self.bot.h.request("GET", "/api/sessions")
            self._sessions = (time.time(), items)
        return items

    async def presence(self) -> None:
        """The bot's status line: "N sessions running" / "idle". At most once per 30 s (Discord allows 5 per 20 s), only when it changed."""
        if time.time() - self.presence_at < 30:
            return
        n = sum(1 for s in await self.sessions_cached(30) if s.get("state") == "running")
        if n == self.presence_n:
            return
        t = self.bot.t
        text = t("presence_idle") if n == 0 else t("presence_1") if n == 1 else t("presence_n", n=n)
        await self.bot.gw.update_presence(text, "online" if n else "idle")
        self.presence_n, self.presence_at = n, time.time()

    def reload(self) -> None:
        """Settings changed in the Harness page apply without a restart."""
        new = config.load_settings()
        if not new["owner_id"]:                                  # never go from an owner to nobody on a bad read
            new["owner_id"] = self.bot.owner
        self.bot.cfg.update(new)
        self.bot.owner = self.bot.cfg["owner_id"]

    def write_status(self) -> None:
        b = self.bot
        d = {"at": time.time(), "version": __version__, "connected": b.gw.ready.is_set(), "bot_id": b.gw.user_id,
             "guild": b.lay.get("guild", ""), "running": len(b.followers), "threads": len(b.store.data["threads"]),
             "projects": len(b.lay.get("projects", {}))}
        try:
            (config.state_dir() / "status.json").write_text(json.dumps(d))
        except OSError:
            pass

    async def flags(self) -> None:
        """Buttons of the Harness page leave a flag file; the bridge does the job on its next tick."""
        d = config.state_dir()
        if (d / "sync.flag").exists():
            (d / "sync.flag").unlink(missing_ok=True)
            await self.bot.sync_layout()
        if (d / "test.flag").exists():
            (d / "test.flag").unlink(missing_ok=True)
            ch = self.bot.lay.get("alerts")
            if ch:
                await self.bot.rest.send(ch, "✅ " + self.bot.t("test_ok"))

    def channel_for(self, e: dict) -> str | None:
        if e.get("agent"):
            th = self.st["agents"].get(e["agent"], {}).get("thread")
            if th:
                return th
        key = route(e)
        return self.bot.lay.get(key) or (self.bot.lay.get("notifications") if key == "agents" else None)

    # --- feed ------------------------------------------------------------------------------------------------

    async def feed(self) -> None:
        d = await self.bot.h.request("GET", "/api/feed", params={"limit": 50})
        events = d.get("events", [])
        st = self.st
        if st["feed_last"] is None:                              # first run: start from now, never replay history
            st["feed_last"] = max((e["id"] for e in events), default=0)
            return self.bot.store.save()
        byid = {e["id"]: e for e in events}
        for e in sorted((x for x in events if x["id"] > st["feed_last"]), key=lambda x: x["id"]):
            try:
                ch = None if e.get("source") in (self.bot.cfg.get("feed_skip_sources") or []) else self.channel_for(e)
                if ch and not e.get("resolved") and not self.is_approval(e):
                    embed, comps = render(e, self.bot.web_url, self.bot.lang)
                    m = await self.bot.rest.send(ch, "", embeds=[embed], components=comps or None,
                                                 silent=e.get("level") in QUIET)
                    st["posted"][str(e["id"])] = {"channel": ch, "message": m["id"], "done": bool(e.get("resolved")),
                                                  "buttons": any("custom_id" in c for row in comps for c in row["components"])}
                    st["last_post"] = time.time()
            except DiscordError as err:
                if err.transient:
                    n = self.tries[e["id"]] = self.tries.get(e["id"], 0) + 1
                    if n < MAX_TRIES:                            # try again on the next tick, in order
                        log.warning("feed %s: %s (attempt %d/%d)", e["id"], err, n, MAX_TRIES)
                        break
                    log.warning("feed %s: %s - giving up", e["id"], err)
                else:
                    log.warning("feed %s: %s", e["id"], err)
            except Exception:  # noqa: BLE001                    # a malformed event must not block the ones after it
                log.exception("feed %s skipped", e.get("id"))
            self.tries.pop(e["id"], None)
            st["feed_last"] = e["id"]
        for eid, info in list(st["posted"].items()):             # an alert handled elsewhere: show how it ended
            e = byid.get(int(eid))
            read_only = (e and e.get("read") and info.get("buttons") and not info.get("done") and not e.get("resolved")
                         and not str(e.get("ref") or "").startswith("approval:"))        # "seen" on the web: its button goes
            if e and (e.get("resolved") or read_only) and not info.get("done"):
                try:
                    embed, comps = render(e, self.bot.web_url, self.bot.lang)
                    if read_only:
                        embed["color"] = DONE_COLOR
                        embed["fields"] = [{"name": "✓", "value": self.bot.t("seen")}]
                    await self.bot.rest.edit(info["channel"], info["message"], embeds=[embed], components=[])
                except DiscordError as err:
                    if err.transient:
                        continue                                    # tried again on the next tick: the button must not stay on a closed alert
                except Exception:  # noqa: BLE001
                    log.exception("feed edit %s", eid)
                info["done"] = True
        for k in sorted(st["posted"], key=int)[:-150]:
            del st["posted"][k]
        self.bot.store.save()

    def is_approval(self, e: dict) -> bool:
        """A tool-call approval already posted by the approvals poller (with its own buttons): not a second time from the feed."""
        ref = str(e.get("ref") or "")
        return ref.startswith("approval:") and bool(RID.fullmatch(ref[9:])) and bool(self.bot.cfg.get("tool_approvals", True))

    async def act(self, eid: int, action: str) -> dict:
        if not SAFE_ID.fullmatch(action):
            raise HarnessError(400, "bad_action")
        d = await self.bot.h.request("POST", f"/api/feed/{eid}/act/{action}")
        return d.get("event", d)

    # --- agents ------------------------------------------------------------------------------------------------

    async def agents(self) -> None:
        d = await self.bot.h.request("GET", "/api/agents")
        names = [slug(a.get("display_name") or a.get("name", "")) for a in d.get("agents", [])]
        self.dup = {n for n in names if names.count(n) > 1}      # same agent name in several topics: the topic is added to the channel name
        for a in d.get("agents", []):
            try:
                await self._agent(a)
            except DiscordError as e:
                info = self.st["agents"].get(a.get("path", ""))
                if info and info.get("thread") and (e.status == 404 or (isinstance(e.body, dict) and e.body.get("code") == 10003)):
                    log.warning("agent thread %s is gone: a new one is made on the next result", info["thread"])
                    info["thread"] = ""                           # deleted by hand
                else:
                    log.warning("agent %s: %s", a.get("path"), e)
            except HarnessError:
                continue
            except Exception:  # noqa: BLE001
                log.exception("agent %s", a.get("path"))
        self.bot.store.save()

    async def _agent(self, a: dict) -> None:
        st = self.st["agents"]
        path = a["path"]
        p, t, name = a["project"], a["topic"], a["name"]
        th = await self.bot.h.request("GET", f"/api/agents/{seg(p)}/{seg(t)}/{seg(name)}/thread", params={"limit": 10})
        msgs = [m for m in th.get("messages", []) if m.get("kind") == "result"]
        info = st.setdefault(path, {"seen": max([m["at"] for m in th.get("messages", [])], default=time.time()), "thread": ""})
        if info["thread"] and info.get("kind") != "channel":     # an old thread of #agents: from now on the agent has its own channel
            info["thread"] = ""
        if not info["thread"] and not await self._agent_channel(a, info):
            return
        if info.get("kind") == "channel" and info.get("group") != p:
            await self._agent_regroup(a, info)
        fresh = [m for m in msgs if m["at"] > info["seen"]]
        if not fresh:
            return
        for m in sorted(fresh, key=lambda x: x["at"]):
            ok = m.get("ok") is not False
            parts = fmt.chunk(m.get("text") or "…", 4000)
            cut = len(parts) > MAX_PARTS
            parts = parts[:MAX_PARTS]
            if cut:
                parts[-1] = parts[-1] + "\n\n" + self.bot.t("truncated")
            first = info.get("part", 0) if info.get("part_at") == m["at"] else 0       # parts already posted by an earlier try
            for n, part in enumerate(parts):
                if n < first:
                    continue
                embed = agent_embed(part, ok, a.get("display_name") or name, n, len(parts), m)
                link = web_link(self.bot) if n == len(parts) - 1 else None            # "Open in Harness" under the last part
                try:
                    sent = await self.bot.rest.send(info["thread"], "", embeds=[embed], silent=False, components=link)
                except DiscordError as err:
                    tries = self.tries[("agent", path, m["at"])] = self.tries.get(("agent", path, m["at"]), 0) + 1
                    gone = err.status == 404 or (isinstance(err.body, dict) and err.body.get("code") == 10003)
                    if gone or (err.status == 429 and tries < MAX_TRIES):
                        raise                                       # thread gone: agents() makes a new one; rate limited: the next tick resumes at this part (0/5xx: may be posted already, never resent)
                    log.warning("agent %s: result skipped after %d tries: %s", path, tries, err)
                    break
                self.bot.remember(sent["id"], "agent:" + path)
                info["part"], info["part_at"] = n + 1, m["at"]
                self.st["last_post"] = time.time()
            self.tries.pop(("agent", path, m["at"]), None)
            info["seen"] = m["at"]
            info.pop("part", None)
            info.pop("part_at", None)
            self.bot.store.save()                                 # posted: never again after a restart

    async def _agent_cat(self, project: str, check: bool = False) -> str:
        """The category of an agent group (one per Harness project: dev, video…), made on first use.
        check=True: the saved id is verified against the server first (a category deleted by hand is replaced)."""
        b = self.bot
        key = "cat_agents:" + project
        cid = b.lay.get(key)
        if cid and not check:
            return cid
        if check:
            live = {c["id"]: c for c in await b.rest.guild_channels(b.lay["guild"])}
            if cid in live and live[cid]["type"] == 4:
                return cid
            tag = f"AGENTS · {project.upper()}"
            for c in live.values():                                  # a category of that name already exists: reuse it
                if c["type"] == 4 and tag in c["name"].upper():
                    b.lay[key] = c["id"]
                    b.store.save()
                    return c["id"]
        emoji = b.emojis.get(project, "")
        title = f"{emoji or '🤖'}｜AGENTS · {project.upper()}"           # même style que les catégories existantes
        c = await b.rest.create_channel(b.lay["guild"], title[:100], 4, overwrites=private(b.lay["guild"], b.owner, b.gw.user_id))
        b.lay[key] = c["id"]
        b.store.save()
        return c["id"]

    async def _in_agent_cat(self, project: str, call):
        """Runs call(category_id) in the group category. A category deleted by hand (400 parent_id, and no such
        category on the server) is checked and made again, once. A category that still exists (full: 50 channels,
        or refused for another reason) is a real error: raised, not replaced."""
        cat = await self._agent_cat(project)
        try:
            return await call(cat)
        except DiscordError as e:
            if e.status != 400 or "parent_id" not in str(e.body) or await self._agent_cat_live(cat):
                raise
            log.warning("category of %s is gone (%s): checked and made again", project, e)
            return await call(await self._agent_cat(project, check=True))

    async def _agent_cat_live(self, cid: str) -> bool:
        return any(c["id"] == cid and c["type"] == 4 for c in await self.bot.rest.guild_channels(self.bot.lay["guild"]))

    async def _agent_channel(self, a: dict, info: dict) -> bool:
        """A private text channel for the agent, in the category of its group (created once; False when it cannot be made now)."""
        b = self.bot
        if not b.lay.get("guild"):
            return False
        cat = await self._agent_cat(a["project"])
        label = a.get("display_name") or a["name"]
        cname = slug(label)
        if cname in self.dup:
            cname = slug(f"{a['topic']}-{label}")
        topic = f"{a['project']}/{a['topic']} · {label}"
        make = lambda cat: b.rest.create_channel(b.lay["guild"], cname, 0, parent=cat, topic=topic,
                                                 overwrites=private(b.lay["guild"], b.owner, b.gw.user_id))
        ch = await self._in_agent_cat(a["project"], make)
        info["thread"], info["kind"], info["group"] = ch["id"], "channel", a["project"]
        b.store.save()
        await asyncio.sleep(0.7)                                  # channel creation rate limit
        return True

    async def _agent_regroup(self, a: dict, info: dict) -> None:
        """A channel made before the groups existed moves into the category of its group."""
        await self._in_agent_cat(a["project"], lambda cat: self.bot.rest.modify_channel(info["thread"], parent_id=cat))
        info["group"] = a["project"]
        self.bot.store.save()
        await asyncio.sleep(0.5)

    def agent_of_thread(self, channel: str) -> str:
        for path, info in self.st["agents"].items():
            if info.get("thread") == str(channel):
                return path
        return ""

    async def run_agent(self, path: str, text: str, reply_ref: str = "") -> None:
        parts = path.split("/")
        if len(parts) != 6:
            raise HarnessError(400, "bad_agent")
        await self.bot.h.run_agent_path(parts[1], parts[3], parts[5], text)
