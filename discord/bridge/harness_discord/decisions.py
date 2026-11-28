"""Boutons d'action (hors approbations d'outil) : un jeton à usage unique par action en attente.

Un bouton porte `dc:<jeton>:<action>`. Le jeton (8 octets aléatoires) vit dans store.data["decisions"] : il n'a de sens
que pour une action enregistrée, il expire, et il passe une seule fois de « ouvert » à « en cours » puis « fait ».
Deux clics pour une action destructive : « go » demande confirmation (message privé), « ok » exécute.
Si le handler refuse pour une raison passagère (retry), le jeton redevient ouvert, de nouvelle durée, et la carte garde ses boutons.
Un jeton expiré ne ferme pas la carte : le poller la renouvelle.
Le contenu d'un message (titre de PR, texte) n'est jamais exécuté : seuls le jeton et l'action le sont.
Qui peut cliquer : Bot._on_interaction (liste blanche `button_users` + propriétaire). Un refus est silencieux et journalisé."""
from __future__ import annotations

import logging
import re
import secrets
import time
from typing import Any, Awaitable, Callable

from .discord_api import DiscordError

log = logging.getLogger("harness_discord.decisions")

CID = re.compile(r"dc:([0-9a-f]{16}):([a-z]{2,4})", re.ASCII)
GREEN, RED, GREY = 0x57F287, 0xED4245, 0x95A5A6
KEEP = 200

# handler(rec, i) -> (ok, texte court de fin, retry). retry = True : rien n'est fait, la carte reste réessayable.
Handler = Callable[[dict, dict], Awaitable[tuple[bool, str, bool]]]


class Decisions:
    def __init__(self, bot: Any):
        self.bot = bot
        self.handlers: dict[str, Handler] = {}       # kind -> handler

    @property
    def st(self) -> dict:
        return self.bot.store.data.setdefault("decisions", {})

    def ttl(self) -> int:
        return int(self.bot.cfg.get("button_ttl_s", 1800) or 1800)

    def new(self, kind: str, ref: dict) -> str:
        """A fresh token for one action. ref holds what the handler needs (repo, number, sha, card message...)."""
        tok = secrets.token_hex(8)
        self.st[tok] = {"kind": kind, "ref": ref, "state": "open", "exp": time.time() + self.ttl()}
        for k in [k for k, v in self.st.items() if v.get("state") != "open"][:-KEEP]:
            del self.st[k]
        self.bot.store.save()
        return tok

    def revoke(self, tok: str) -> None:
        """Turn a token off (its card was replaced or closed): a click on it is stale."""
        rec = self.st.get(tok)
        if rec and rec.get("state") == "open":
            rec["state"] = "revoked"
            self.bot.store.save()

    async def stale(self, i: dict, key: str = "btn_stale") -> None:
        await self.bot.rest.respond(i, 4, self.bot.t(key), ephemeral=True)

    async def stale_in_place(self, i: dict, act: str, key: str = "btn_stale") -> None:
        """A dead button: on the « Oui, confirmer » question (act ok) the answer replaces it; else a new private answer."""
        if act == "ok":
            return await self.bot.rest.respond(i, 7, self.bot.t(key), components=[])
        await self.stale(i, key)

    async def on_component(self, i: dict) -> None:
        b = self.bot
        m = CID.fullmatch(str((i.get("data") or {}).get("custom_id") or ""))
        if not m:
            return await self.stale(i)
        tok, act = m[1], m[2]
        rec = self.st.get(tok)
        if not rec or rec.get("state") != "open":
            return await self.stale_in_place(i, act)
        if time.time() >= rec.get("exp", 0):
            rec["state"] = "expired"                                 # the card stays: the poll renews its buttons
            b.store.save()
            return await self.stale_in_place(i, act, "btn_expired")
        kind = rec["kind"]
        if act == "go":                                              # first click: ask, nothing happens yet
            return await b.rest.respond(i, 4, b.t("pr_confirm_" + kind.split("-", 1)[-1], ref=rec["ref"].get("label", "")),
                                        ephemeral=True, components=[{"type": 1, "components": [
                                            {"type": 2, "style": 4 if kind == "pr-refuse" else 3,
                                             "label": b.t("pr_confirm_btn"), "custom_id": f"dc:{tok}:ok"}]}])
        if act != "ok" or kind not in self.handlers:
            return await self.stale(i)
        rec["state"] = "running"                                     # before any await: a double click finds it running
        b.store.save()
        await b.rest.respond(i, 6)
        try:
            ok, text, retry = await self.handlers[kind](rec, i)
        except Exception as e:  # noqa: BLE001
            log.exception("decision %s", kind)
            ok, text, retry = False, f"{type(e).__name__}", True
        label = rec["ref"].get("label", "")
        if retry:                                                    # nothing done: the same button works again
            rec["state"], rec["exp"] = "open", time.time() + self.ttl()
            b.store.save()
            b.audit.log("bouton", f"{kind} {label}", "reporté " + text[:100])
            await self.note(rec, text)
            return await self.answer(i, text)
        rec["state"] = "done"
        b.store.save()
        b.audit.log("bouton", f"{kind} {label}", ("ok " if ok else "refus ") + text[:100])
        await self.close(rec, text, GREEN if ok else RED)
        await self.answer(i, text)

    async def answer(self, i: dict, text: str) -> None:
        """The clicker always gets a visible answer, in the same message: the « Oui, confirmer » question is edited
        in place (its button goes), so there is no second message. The card may be gone: this still answers."""
        try:
            await self.bot.rest.edit_original(i, self.bot.gw.app_id, text[:1900] or "ok", components=[])
        except DiscordError as e:
            log.warning("decision answer: %s", e)

    async def close(self, rec: dict, text: str, color: int) -> None:
        """Take the buttons away from the card and write how it ended."""
        ref = rec.get("ref") or {}
        if not ref.get("channel") or not ref.get("message"):
            return
        embed = dict(ref.get("embed") or {"title": ref.get("label", "")})
        embed["color"] = color
        embed["fields"] = [f for f in embed.get("fields", []) if f.get("name") != "✓"] + [{"name": "✓", "value": text[:900]}]
        try:
            await self.bot.rest.edit(ref["channel"], ref["message"], components=[], embeds=[embed])
        except DiscordError as e:
            log.warning("decision card edit: %s", e)

    async def note(self, rec: dict, text: str) -> None:
        """Write why the action did not happen yet; the buttons stay on the card."""
        ref = rec.get("ref") or {}
        if not ref.get("channel") or not ref.get("message"):
            return
        embed = dict(ref.get("embed") or {"title": ref.get("label", "")})
        embed["fields"] = [f for f in embed.get("fields", []) if f.get("name") != "✓"] + [{"name": "✓", "value": text[:900]}]
        try:
            await self.bot.rest.edit(ref["channel"], ref["message"], embeds=[embed])
        except DiscordError as e:
            log.warning("decision card note: %s", e)
