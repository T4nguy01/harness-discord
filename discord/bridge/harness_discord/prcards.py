"""Cartes de pull request à valider (Discord), avec Fusionner / Voir / Refuser.

Source : la politique du PR Steward (approvals.yml). Seules les PR au verdict « accord-proprietaire » ont une carte.
Fusionner : deux clics (Decisions). Refuser n'enregistre que la décision : la PR reste ouverte. Au clic « ok », la PR est relue sur GitHub et doit encore correspondre :
ouverte, même commit, même cible et mêmes étiquettes que sur la carte, verdict toujours « accord-proprietaire ».
Fusionner exige en plus : pas brouillon, CI verte (CANCELLED et STALE comptent comme rouge), fusionnable.
Puis `gh pr merge --squash --match-head-commit <sha>` (jamais --admin, jamais --force). Si le contrôle échoue pour une raison passagère (CI en cours, brouillon), la carte garde ses boutons.
Si la PR a changé (commit, cible, étiquettes), la carte est fermée et le poller la reposte à jour.
Les jetons arrivent à expiration : le poller les renouvelle avant l'échéance. Désactivé tant que `pr_repos` est vide."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import fmt
from .approvals import Approvals
from .discord_api import DiscordError

log = logging.getLogger("harness_discord.prcards")

ORANGE, GREY = 0xE67E22, 0x95A5A6
BAD_CHECKS = ("CANCELLED", "STALE")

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


def labels_of(pr: dict) -> list[str]:
    return sorted(str(lb.get("name") or "") for lb in pr.get("labels") or [])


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
        ch = b.cfg.get("pr_channel") or b.lay.get("prs") or b.lay.get("alerts")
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
            elif self.st[key].get("sha") != pr.get("headRefOid") or self.needs_renew(key):
                await self.refresh(key, repo, pr)
        for key in [k for k in list(self.st) if k not in live and k.split("#")[0] in ok_repos]:
            await self.drop(key, self.bot.t("pr_gone"))

    def needs_renew(self, key: str) -> bool:
        """A token of this card is spent, expired, or about to expire before the next poll: the card gets new ones."""
        now, margin = time.time(), int(self.bot.cfg.get("pr_poll_s", 600) or 600)
        for tok in self.st[key].get("tokens", []):
            rec = self.bot.decisions.st.get(tok) or {}
            state = rec.get("state")
            if state in (None, "expired", "revoked") or (state == "open" and rec.get("exp", 0) <= now + margin):
                return True
        return False

    def ci_state(self, pr: dict) -> str:
        """Steward's state, but CANCELLED and STALE checks count as red (not green)."""
        st = self.steward().checks_state(pr)
        if st == "ok" and any((c.get("conclusion") or c.get("state") or "") in BAD_CHECKS for c in pr.get("statusCheckRollup") or []):
            return "fail"
        return st

    def ref_of(self, key: str, repo: str, pr: dict) -> dict:
        """What the card's buttons need to act later: the commit, the target and the labels the owner saw."""
        return {"label": key, "repo": repo, "n": pr["number"], "sha": pr.get("headRefOid"), "key": key,
                "base": pr.get("baseRefName"), "labels": labels_of(pr)}

    @staticmethod
    def risk(why: list, pr: dict) -> tuple[str, str]:
        """(niveau, clé de texte) d'après les motifs du Steward et la taille du diff. raccourci : règle simple, à affiner si les motifs changent."""
        txt = " ".join(why).lower()
        size = int(pr.get("additions") or 0) + int(pr.get("deletions") or 0)
        if "protégée" in txt or "majeure" in txt:
            return "high", "pr_risk_high"
        if "tierce" in txt or "lecture seule" in txt or size > 500:
            return "mid", "pr_risk_mid"
        return "low", "pr_risk_low"

    def card(self, key: str, repo: str, pr: dict, why: list, tokens: tuple[str, str]) -> tuple[dict, list]:
        """Carte courte : titre de la PR en grand, puis auteur, CI, taille, risque. Tout dans la description (lisible en thème clair et sombre)."""
        t = self.bot.t
        ci = {"ok": "pr_ci_ok_s", "pending": "pr_ci_pending_s", "fail": "pr_ci_fail_s", "none": "pr_ci_none_s"}
        icon = {"ok": "🟢", "pending": "🟡", "fail": "🔴", "none": "⚪"}
        state = self.ci_state(pr)
        level, rk = self.risk(why, pr)
        author = str((pr.get("author") or {}).get("login") or "?")
        size = t("pr_size", add=int(pr.get("additions") or 0), dele=int(pr.get("deletions") or 0), files=int(pr.get("changedFiles") or 0))
        why_s = fmt.clip("; ".join(str(w) for w in why), 200)
        lines = [f"## {fmt.clip(str(pr.get('title') or ''), 200)}", "",
                 f"👤 **{t('pr_f_author')}** : {fmt.clip(author, 60)}",
                 f"{icon.get(state, '⚪')} **{t('pr_f_ci')}** : {t(ci.get(state, 'pr_ci_none_s'))}",
                 f"📏 **{t('pr_f_size')}** : {size}",
                 f"{ {'high': '🔴', 'mid': '🟠', 'low': '🟢'}[level] } **{t('pr_f_risk')}** : {t(rk)}" + (f" ({why_s})" if why_s and level != "low" else "")]
        embed = {"title": fmt.clip(t("pr_title", ref=repo, n=pr["number"]), 240), "color": ORANGE, "description": "\n".join(lines),
                 "footer": {"text": f"{key} · {str(pr.get('headRefOid') or '')[:7]} → {pr.get('baseRefName') or '?'}"}}
        comps = [{"type": 1, "components": [
            {"type": 2, "style": 3, "label": "✅ " + t("pr_merge"), "custom_id": f"dc:{tokens[0]}:go"},
            {"type": 2, "style": 4, "label": "❌ " + t("pr_refuse"), "custom_id": f"dc:{tokens[1]}:go"},
            {"type": 2, "style": 5, "label": "🔗 " + t("pr_view"), "url": f"https://github.com/{repo}/pull/{pr['number']}"}]}]
        return embed, comps

    async def post(self, key: str, repo: str, pr: dict, ch: str) -> None:
        d, b = self.bot.decisions, self.bot
        why = self.steward().verdict(repo, pr, self.me)[1]
        ref = self.ref_of(key, repo, pr)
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
        """New commit, or tokens to renew: the old buttons are turned off, the card shows the current PR with new buttons."""
        d, b, old = self.bot.decisions, self.bot, self.st[key]
        for tok in old.get("tokens", []):
            d.revoke(tok)
        ref = self.ref_of(key, repo, pr)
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
        """The card is closed here (merged, closed, or changed): its tokens are turned off, the next poll decides again."""
        for tok in self.st.pop(key, {}).get("tokens", []):
            self.bot.decisions.revoke(tok)
        self.bot.store.save()

    def bind(self, tokens: tuple[str, str], ch: str, mid: str, embed: dict) -> None:
        """Tell each token where its card is, so the handler can close it."""
        for tok in tokens:
            rec = self.bot.decisions.st[tok]
            rec["ref"].update(channel=ch, message=mid, embed=embed)

    # --- actions (called by Decisions after the second click) ----------------------------------------------------------

    async def guard(self, rec: dict, need_ci: bool) -> tuple[str | None, bool]:
        """(None, False) when the PR still is the one on the card and may be acted on.
        Else (reason for the owner, final): final = the card is closed (PR changed); not final = the buttons stay."""
        t, ref = self.bot.t, rec["ref"]
        sw = self.steward()
        # « state » : pr list le filtre (--state open) et ne le renvoie pas ; pr view oui. Sans lui, Fusionner refuse toujours.
        rc, out, err = await self.gh("pr", "view", str(ref["n"]), "--repo", ref["repo"], "--json", sw.FIELDS + ",state")
        if rc != 0:
            return t("pr_guard", why=t("pr_gh", why=err.strip()[:80])), False
        pr = json.loads(out or "{}")
        if pr.get("state") != "OPEN" or pr.get("headRefOid") != ref["sha"]:
            return t("pr_gone"), True
        if pr.get("baseRefName") != ref.get("base") or labels_of(pr) != ref.get("labels"):
            return t("pr_changed"), True
        if sw.verdict(ref["repo"], pr, self.me)[0] != "accord-proprietaire":
            return t("pr_changed"), True
        if not need_ci:
            return None, False
        if pr.get("isDraft"):
            return t("pr_guard", why=t("pr_draft")), False
        cs = self.ci_state(pr)
        if cs != "ok":
            return t("pr_guard", why=t("pr_ci_" + cs)), False
        if pr.get("mergeable") != "MERGEABLE":
            return t("pr_guard", why=t("pr_conflict")), False
        return None, False

    async def merge(self, rec: dict, i: dict) -> tuple[bool, str, bool]:
        t, ref = self.bot.t, rec["ref"]
        why, final = await self.guard(rec, need_ci=True)
        if why:
            return self.stop(ref, why, final)
        rc, _, err = await self.gh("pr", "merge", str(ref["n"]), "--repo", ref["repo"], "--squash", "--delete-branch",
                                   "--match-head-commit", ref["sha"])
        if rc != 0:
            return self.stop(ref, t("pr_guard", why=t("pr_gh", why=err.strip()[:80])), False)
        self.forget(ref["key"])
        return True, t("pr_merged", who=Approvals.who(i)), False

    async def refuse(self, rec: dict, i: dict) -> tuple[bool, str, bool]:
        t, ref = self.bot.t, rec["ref"]
        why, final = await self.guard(rec, need_ci=False)
        if why:
            return self.stop(ref, why, final)
        self.forget(ref["key"])                                      # décision enregistrée seulement : la PR reste ouverte
        return True, t("pr_refused", who=Approvals.who(i)), False

    def stop(self, ref: dict, why: str, final: bool) -> tuple[bool, str, bool]:
        """A refused action. Final: the card closes and the poll posts the PR again. Else the buttons stay (retry)."""
        if final:
            self.forget(ref["key"])
        return False, why, not final
