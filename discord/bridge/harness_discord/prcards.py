"""Cartes de pull request à valider (Discord), avec Fusionner / Voir / Refuser.

Source : la politique du PR Steward (approvals.yml). Seules les PR au verdict « accord-proprietaire » ont une carte.
Fusionner et Refuser : deux clics (Decisions). Au clic « ok », la PR est relue sur GitHub et doit encore correspondre :
ouverte, pas brouillon, CI verte, fusionnable, même commit que sur la carte. Puis `gh pr merge --squash
--match-head-commit <sha>` (jamais --admin, jamais --force). Refuser = fermer la PR avec un commentaire.
Désactivé tant que `pr_repos` est vide."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import fmt
from .approvals import Approvals
from .discord_api import DiscordError

log = logging.getLogger("harness_discord.prcards")

ORANGE, GREY = 0xE67E22, 0x95A5A6
VIEW = "number,title,state,isDraft,headRefOid,mergeable,statusCheckRollup,baseRefName"
REFUSE_NOTE = "Fermée (refusée) depuis Discord par le propriétaire."

GhFn = Callable[..., Awaitable[tuple[int, str, str]]]


async def gh(*args: str) -> tuple[int, str, str]:
    """Run gh with an argument list (no shell). Returns (code, stdout, stderr)."""
    try:
        p = await asyncio.create_subprocess_exec("gh", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(p.communicate(), 90)
    except (OSError, asyncio.TimeoutError) as e:
        return 1, "", type(e).__name__
    return p.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def load_steward(path: str):
    """The PR Steward module, read from its own folder (its policy file is next to it)."""
    spec = importlib.util.spec_from_file_location("pr_steward", Path(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PrCards:
    def __init__(self, bot: Any, gh_fn: GhFn = gh, steward: Any = None):
        self.bot = bot
        self.gh = gh_fn
        self._steward = steward
        self.me = ""

    @property
    def st(self) -> dict:
        """"repo#n" -> {channel, message, sha, embed, tokens}."""
        return self.bot.store.data.setdefault("prcards", {})

    def handlers(self) -> dict:
        return {"pr-merge": self.merge, "pr-refuse": self.refuse}

    def steward(self):
        if self._steward is None:
            self._steward = load_steward(str(self.bot.cfg.get("pr_steward_py") or ""))
        return self._steward

    async def run(self) -> None:
        await self.bot.gw.ready.wait()
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001  the loop must survive a GitHub outage
                log.exception("pr cards")
            await asyncio.sleep(int(self.bot.cfg.get("pr_poll_s", 600) or 600))

    # --- poller ------------------------------------------------------------------------------------------------------

    async def tick(self) -> None:
        b = self.bot
        repos = [r for r in (b.cfg.get("pr_repos") or []) if isinstance(r, str) and "/" in r]
        ch = b.cfg.get("pr_channel") or b.lay.get("alerts")
        if not repos or not ch:
            return
        sw = self.steward()
        if not self.me:
            rc, out, _ = await self.gh("api", "user", "-q", ".login")
            self.me = out.strip() if rc == 0 else ""
            if not self.me:
                return
        live: dict[str, tuple[str, dict]] = {}
        ok_repos = set()
        for repo in repos:
            rc, out, err = await self.gh("pr", "list", "--repo", repo, "--state", "open", "-L", "50", "--json", sw.FIELDS)
            if rc != 0:
                log.warning("pr cards: gh %s: %s", repo, err.strip()[:120])
                continue
            ok_repos.add(repo)
            for pr in json.loads(out or "[]"):
                kind, _ = sw.verdict(repo, pr, self.me)
                if kind == "accord-proprietaire":
                    live[f"{repo}#{pr['number']}"] = (repo, pr)
        for key, (repo, pr) in live.items():
            if key not in self.st:
                await self.post(key, repo, pr, ch)
            elif self.st[key].get("sha") != pr.get("headRefOid"):
                await self.refresh(key, repo, pr)
        for key in [k for k in list(self.st) if k not in live and k.split("#")[0] in ok_repos]:
            await self.drop(key, self.bot.t("pr_gone"))

    def card(self, key: str, repo: str, pr: dict, why: list, tokens: tuple[str, str]) -> tuple[dict, list]:
        t = self.bot.t
        sw = self.steward()
        ci = {"ok": "pr_ci_ok", "pending": "pr_ci_pending", "fail": "pr_ci_fail", "none": "pr_ci_none"}
        state = sw.checks_state(pr)
        embed = {"title": fmt.clip(t("pr_title", ref=key), 240), "color": ORANGE, "description": fmt.clip(str(pr.get("title") or ""), 300),
                 "fields": [{"name": t("pr_f_repo"), "value": repo, "inline": True},
                            {"name": t("pr_f_base"), "value": str(pr.get("baseRefName") or "?"), "inline": True},
                            {"name": t("pr_f_ci"), "value": t(ci.get(state, "pr_ci_none")), "inline": True},
                            {"name": t("pr_f_why"), "value": fmt.clip("; ".join(why), 500) or "–"},
                            {"name": t("pr_f_commit"), "value": str(pr.get("headRefOid") or "")[:7] or "–", "inline": True}],
                 "footer": {"text": key}}
        comps = [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": "✅ " + t("pr_merge"), "custom_id": f"dc:{tokens[0]}:go"},
            {"type": 2, "style": 4, "label": "❌ " + t("pr_refuse"), "custom_id": f"dc:{tokens[1]}:go"},
            {"type": 2, "style": 5, "label": "🔗 " + t("pr_view"), "url": f"https://github.com/{repo}/pull/{pr['number']}"}]}]
        return embed, comps

    async def post(self, key: str, repo: str, pr: dict, ch: str) -> None:
        d, b = self.bot.decisions, self.bot
        why = self.steward().verdict(repo, pr, self.me)[1]
        ref = {"label": key, "repo": repo, "n": pr["number"], "sha": pr.get("headRefOid"), "key": key}
        tokens = (d.new("pr-merge", dict(ref)), d.new("pr-refuse", dict(ref)))
        embed, comps = self.card(key, repo, pr, why, tokens)
        try:
            m = await b.rest.send(ch, "", embeds=[embed], components=comps)
        except DiscordError as e:
            for tok in tokens:
                d.revoke(tok)
            return log.warning("pr card %s not posted: %s", key, e)
        self.bind(tokens, ch, m["id"], embed)
        self.st[key] = {"channel": ch, "message": m["id"], "sha": pr.get("headRefOid"), "embed": embed, "tokens": list(tokens)}
        b.store.save()

    async def refresh(self, key: str, repo: str, pr: dict) -> None:
        """The head commit moved: the old buttons are turned off, the card shows the new commit with new buttons."""
        d, b, old = self.bot.decisions, self.bot, self.st[key]
        for tok in old.get("tokens", []):
            d.revoke(tok)
        ref = {"label": key, "repo": repo, "n": pr["number"], "sha": pr.get("headRefOid"), "key": key}
        tokens = (d.new("pr-merge", dict(ref)), d.new("pr-refuse", dict(ref)))
        embed, comps = self.card(key, repo, pr, self.steward().verdict(repo, pr, self.me)[1], tokens)
        try:
            await b.rest.edit(old["channel"], old["message"], embeds=[embed], components=comps)
        except DiscordError as e:
            return log.warning("pr card %s refresh: %s", key, e)
        self.bind(tokens, old["channel"], old["message"], embed)
        old.update(sha=pr.get("headRefOid"), embed=embed, tokens=list(tokens))
        b.store.save()

    async def drop(self, key: str, text: str) -> None:
        """No longer waiting for the owner (merged, closed, or its approval is not needed any more): grey card, no buttons."""
        b, old = self.bot, self.st.pop(key)
        for tok in old.get("tokens", []):
            self.bot.decisions.revoke(tok)
        embed = dict(old.get("embed") or {"title": key})
        embed.update(color=GREY, fields=[f for f in embed.get("fields", []) if f.get("name") != "✓"] + [{"name": "✓", "value": text}])
        b.store.save()
        try:
            await b.rest.edit(old["channel"], old["message"], embeds=[embed], components=[])
        except DiscordError as e:
            log.warning("pr card %s drop: %s", key, e)

    def forget(self, key: str) -> None:
        """The PR is done here (merged or closed): its other button is turned off too."""
        for tok in self.st.pop(key, {}).get("tokens", []):
            self.bot.decisions.revoke(tok)
        self.bot.store.save()

    def bind(self, tokens: tuple[str, str], ch: str, mid: str, embed: dict) -> None:
        """Tell each token where its card is, so the handler can close it."""
        for tok in tokens:
            rec = self.bot.decisions.st[tok]
            rec["ref"].update(channel=ch, message=mid, embed=embed)

    # --- actions (called by Decisions after the second click) ----------------------------------------------------------

    async def guard(self, rec: dict, need_ci: bool) -> str | None:
        """None when the PR still is the one on the card and may be acted on. Else the reason, for the owner."""
        t, ref = self.bot.t, rec["ref"]
        rc, out, err = await self.gh("pr", "view", str(ref["n"]), "--repo", ref["repo"], "--json", VIEW)
        if rc != 0:
            return t("pr_guard", why="gh " + err.strip()[:80])
        pr = json.loads(out or "{}")
        if pr.get("state") != "OPEN" or pr.get("headRefOid") != ref["sha"]:
            return t("pr_gone")
        if not need_ci:
            return None
        if pr.get("isDraft"):
            return t("pr_guard", why=t("pr_draft"))
        cs = self.steward().checks_state(pr)
        if cs != "ok":
            return t("pr_guard", why=t("pr_ci_" + cs))
        if pr.get("mergeable") != "MERGEABLE":
            return t("pr_guard", why=t("pr_conflict"))
        return None

    async def merge(self, rec: dict, i: dict) -> tuple[bool, str]:
        t, ref = self.bot.t, rec["ref"]
        why = await self.guard(rec, need_ci=True)
        if why:
            return False, why
        rc, _, err = await self.gh("pr", "merge", str(ref["n"]), "--repo", ref["repo"], "--squash", "--delete-branch",
                                   "--match-head-commit", ref["sha"])
        if rc != 0:
            return False, t("pr_guard", why="gh " + err.strip()[:80])
        self.forget(ref["key"])
        return True, t("pr_merged", who=Approvals.who(i))

    async def refuse(self, rec: dict, i: dict) -> tuple[bool, str]:
        t, ref = self.bot.t, rec["ref"]
        why = await self.guard(rec, need_ci=False)
        if why:
            return False, why
        rc, _, err = await self.gh("pr", "close", str(ref["n"]), "--repo", ref["repo"], "--comment", REFUSE_NOTE)
        if rc != 0:
            return False, t("pr_guard", why="gh " + err.strip()[:80])
        self.forget(ref["key"])
        return True, t("pr_closed", who=Approvals.who(i))
