"""Boutons d'action : Accord / Refuser / Plus tard (approbations), Fusionner / Voir / Refuser (PR).

Faux Discord et faux gh : rien ne part vers Discord ni GitHub. Le vrai PR Steward (politique approvals.yml) est lu
depuis son dossier ; le test est sauté s'il n'est pas là."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_discord import prcards
from harness_discord.approvals import GREY
from harness_discord.bot import Bot
from harness_discord.store import Store

OWNER = "111"
OTHER = "999"
STEWARD = "/root/maxxing/projects/dev/topics/equipe/pr-steward/steward.py"
REPO = "T4-Tech/Multitool-Web"
RID = "0123456789abcdef"
SHA = "a" * 40
NEW_SHA = "b" * 40

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(not Path(STEWARD).exists(), reason="PR Steward absent")]


class FakeRest:
    def __init__(self):
        self.sent, self.edits, self.responses, self.followups = [], [], [], []
        self.n = 0

    async def send(self, ch, content="", *, components=None, embeds=None, **kw):
        self.n += 1
        m = {"id": f"m{self.n}", "channel": ch, "components": components or [], "embeds": embeds or []}
        self.sent.append(m)
        return {"id": m["id"]}

    async def edit(self, ch, mid, content=None, components=None, embeds=None, **kw):
        self.edits.append({"channel": ch, "id": mid, "components": components, "embeds": embeds})
        return {}

    async def respond(self, i, kind, content=None, components=None, ephemeral=False, embeds=None):
        self.responses.append({"id": i["id"], "kind": kind, "content": content, "ephemeral": ephemeral, "components": components,
                               "embeds": embeds})

    async def followup(self, i, app, content, ephemeral=False, components=None, embeds=None):
        self.followups.append(content)

    async def edit_original(self, i, app, content=None, components=None, embeds=None):
        self.followups.append(content)


class FakeGh:
    """Answers the gh calls the PR cards make, and records them."""

    def __init__(self, pr):
        self.pr, self.calls, self.delay, self.rc = pr, [], 0.0, 0

    async def __call__(self, *args):
        self.calls.append(args)
        if args[:2] == ("pr", "list"):
            return 0, json.dumps([self.pr]), ""
        if args[:2] == ("pr", "view"):
            return 0, json.dumps(self.pr), ""
        if args[:2] == ("api", "user"):
            return 0, "bot-claude", ""
        if args[:2] in (("pr", "merge"), ("pr", "close")):
            await asyncio.sleep(self.delay)
            return self.rc, "", "boom" if self.rc else ""
        return 1, "", "unexpected"

    def did(self, verb):
        return [c for c in self.calls if c[:2] == ("pr", verb)]


def pr(**kw):
    d = {"number": 7, "title": "Corriger le rendu", "url": f"https://github.com/{REPO}/pull/7", "headRefName": "feat/x",
         "baseRefName": "master", "isDraft": False, "author": {"login": "claude"}, "body": "", "labels": [], "headRefOid": SHA,
         "mergeable": "MERGEABLE", "statusCheckRollup": [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}],
         "isCrossRepository": False, "state": "OPEN", "reviewDecision": "", "comments": [], "reviews": [],
         "createdAt": "2026-11-28T00:00:00Z", "changedFiles": 1}
    d.update(kw)
    return d


def make_bot(tmp_path, pr_data=None, cfg=None):
    store = Store(tmp_path / "state.json")
    settings = {"owner_id": OWNER, "pr_repos": [REPO], "pr_channel": "AL", "pr_steward_py": STEWARD, "button_users": [],
                "button_ttl_s": 1800, "approval_snooze_min": 60, **(cfg or {})}
    gw = SimpleNamespace(ready=asyncio.Event(), app_id="APP")
    gw.ready.set()
    bot = Bot(None, FakeRest(), gw, store, settings, "fr", "http://web")
    bot.lay["alerts"] = "AL"
    bot.gh = FakeGh(pr_data or pr())
    bot.prcards.gh = bot.gh
    return bot


def inter(cid, user=OWNER, mid="m1", iid="I1", typ=3):
    return {"id": iid, "token": "tok", "type": typ, "application_id": "APP", "channel_id": "AL", "data": {"custom_id": cid},
            "member": {"user": {"id": user}}, "message": {"id": mid}}


def audit(bot):
    p = Path(bot.store.path).parent / "audit.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


async def post_card(bot):
    """One tick: the PR is waiting for the owner, its card is posted. Returns (merge token, refuse token)."""
    await bot.prcards.tick()
    comps = bot.rest.sent[-1]["components"][0]["components"]
    toks = [c["custom_id"].split(":")[1] for c in comps if c.get("custom_id", "").startswith("dc:")]
    return toks[0], toks[1]


def responded(bot, iid="I1"):
    return [r for r in bot.rest.responses if r["id"] == iid]


async def test_card_is_posted_with_merge_refuse_and_view(tmp_path):
    bot = make_bot(tmp_path)
    tm, tr = await post_card(bot)
    card = bot.rest.sent[-1]
    assert card["channel"] == "AL" and card["embeds"][0]["color"] == prcards.ORANGE
    row = card["components"][0]["components"]
    assert [c["label"].split(" ", 1)[1] for c in row] == ["Fusionner la PR", "Refuser (reste ouverte)", "Voir sur GitHub"]
    assert row[2]["url"] == f"https://github.com/{REPO}/pull/7" and row[2]["style"] == 5
    assert tm != tr and bot.decisions.st[tm]["state"] == "open"
    await bot.prcards.tick()                                          # same commit: no second card
    assert len(bot.rest.sent) == 1


async def test_merge_needs_two_clicks_then_squashes_on_the_same_commit(tmp_path):
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    first = responded(bot)[-1]
    assert first["kind"] == 4 and first["ephemeral"] and bot.gh.did("merge") == []     # first click: only a question
    assert first["components"][0]["components"][0]["custom_id"] == f"dc:{tm}:ok"
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    args = bot.gh.did("merge")[0]
    assert args == ("pr", "merge", "7", "--repo", REPO, "--squash", "--delete-branch", "--match-head-commit", SHA)
    assert "--admin" not in args and "--force" not in args
    assert bot.decisions.st[tm]["state"] == "done"
    assert bot.rest.edits[-1]["components"] == []                    # buttons gone from the card
    assert bot.rest.edits[-1]["embeds"][0]["color"] == 0x57F287
    assert any(a["cmd"] == "bouton" and a["result"].startswith("ok") for a in audit(bot))


async def test_other_user_is_refused_silently_and_logged(tmp_path):
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    await bot._on_interaction(inter(f"dc:{tm}:go", user=OTHER))
    await bot._on_interaction(inter(f"dc:{tm}:ok", user=OTHER, iid="I2"))
    r = bot.rest.responses
    assert [x["kind"] for x in r] == [6, 6] and all(not x["ephemeral"] for x in r)   # no answer at all, no message
    assert bot.gh.did("merge") == [] and bot.decisions.st[tm]["state"] == "open"
    assert any(a["result"].startswith("refus") and a["cmd"] == "bouton" for a in audit(bot))


async def test_listed_user_may_press_but_only_once(tmp_path):
    bot = make_bot(tmp_path, cfg={"button_users": ["555"]})
    bot.buttons_users.add("555")
    tm, _ = await post_card(bot)
    bot.gh.delay = 0.2
    await asyncio.gather(bot._on_interaction(inter(f"dc:{tm}:go", user="555")),
                         bot._on_interaction(inter(f"dc:{tm}:ok", user="555", iid="I2")),
                         bot._on_interaction(inter(f"dc:{tm}:ok", user="555", iid="I3")),
                         bot._on_interaction(inter(f"dc:{tm}:ok", user="555", iid="I4")))
    assert len(bot.gh.did("merge")) == 1                             # a double (or triple) click merges once
    assert [x["kind"] for x in responded(bot, "I4")] == [7]           # the late click: the question is replaced in place


async def test_expired_button_does_nothing_and_the_poll_renews_the_card(tmp_path):
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    bot.decisions.st[tm]["exp"] = time.time() - 1
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    r = responded(bot)[-1]
    assert r["ephemeral"] and "expiré" in r["content"]
    assert bot.decisions.st[tm]["state"] == "expired"
    assert bot.rest.edits == []                                      # the card is kept, its buttons too
    await bot.prcards.tick()                                         # renewed: new tokens, old ones off
    new_tm = bot.rest.edits[-1]["components"][0]["components"][0]["custom_id"].split(":")[1]
    assert new_tm != tm
    await bot._on_interaction(inter(f"dc:{new_tm}:go"))
    await bot._on_interaction(inter(f"dc:{new_tm}:ok", iid="I2"))
    assert len(bot.gh.did("merge")) == 1


async def test_cancelled_check_is_red_and_the_card_stays_retryable(tmp_path):
    bot = make_bot(tmp_path, pr_data=pr(statusCheckRollup=[{"__typename": "CheckRun", "status": "COMPLETED",
                                                            "conclusion": "CANCELLED"}]))
    tm, _ = await post_card(bot)
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert bot.gh.did("merge") == []
    assert bot.decisions.st[tm]["state"] == "open"                   # buttons stay, the click can be retried
    assert bot.rest.edits[-1]["components"] is None                  # card not closed


async def test_pending_ci_keeps_buttons_then_merges_when_green(tmp_path):
    bot = make_bot(tmp_path, pr_data=pr(statusCheckRollup=[{"__typename": "CheckRun", "status": "IN_PROGRESS"}]))
    tm, _ = await post_card(bot)
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert bot.gh.did("merge") == [] and bot.decisions.st[tm]["state"] == "open"
    bot.gh.pr["statusCheckRollup"] = [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}]
    await bot._on_interaction(inter(f"dc:{tm}:go", iid="I3"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I4"))
    assert len(bot.gh.did("merge")) == 1


async def test_changed_label_closes_the_card_and_the_poll_posts_it_again(tmp_path):
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    bot.gh.pr["labels"] = [{"name": "major"}]                        # labels changed after the card
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert bot.gh.did("merge") == []
    assert bot.rest.edits[-1]["components"] == []                    # card closed
    await bot.prcards.tick()                                         # the PR is still waiting: a new card
    assert bot.rest.sent[-1]["components"]


async def test_card_is_stale_when_the_commit_changed_since(tmp_path):
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    bot.gh.pr["headRefOid"] = NEW_SHA                                # someone pushed after the card
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert bot.gh.did("merge") == []
    assert "changée" in bot.rest.edits[-1]["embeds"][0]["fields"][-1]["value"]
    assert bot.decisions.st[tm]["state"] == "done"


async def test_red_ci_is_refused_without_merging(tmp_path):
    red = [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE", "name": "ci"}]
    bot = make_bot(tmp_path)
    tm, _ = await post_card(bot)
    bot.gh.pr = pr(statusCheckRollup=red)                            # ...then CI turns red
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert bot.gh.did("merge") == []
    assert "rouge" in bot.rest.edits[-1]["embeds"][0]["fields"][-1]["value"]


async def test_refuse_records_the_decision_without_closing_the_pr(tmp_path):
    bot = make_bot(tmp_path)
    _, tr = await post_card(bot)
    await bot._on_interaction(inter(f"dc:{tr}:go"))
    await bot._on_interaction(inter(f"dc:{tr}:ok", iid="I2"))
    assert bot.gh.did("close") == [] and bot.gh.did("merge") == []
    assert any(a["cmd"] == "bouton" and "ok" in a["result"] for a in audit(bot))


async def test_unknown_or_forged_token_is_stale(tmp_path):
    bot = make_bot(tmp_path)
    await post_card(bot)
    await bot._on_interaction(inter("dc:ffffffffffffffff:ok"))
    await bot._on_interaction(inter("dc:not-a-token:ok", iid="I2"))
    assert [r["kind"] for r in bot.rest.responses] == [7, 4]           # jeton révoqué : question remplacée ; id forgé : réponse privée
    assert bot.gh.did("merge") == []


async def test_approval_plus_tard_goes_grey_then_comes_back(tmp_path):
    bot = make_bot(tmp_path)
    ap = bot.relay.approvals
    ap.st[RID] = {"channel": "AL", "message": "m9", "session": "", "tool": "Bash", "rule": "", "done": False}
    ap.embeds[RID] = {"title": "t", "color": 0xE67E22, "description": "x", "fields": []}
    await bot._on_interaction(inter(f"ap:l:{RID}", mid="m9"))
    r = responded(bot)[-1]
    assert r["kind"] == 7 and r["embeds"][0]["color"] == GREY and r["components"] == []   # grey, no buttons
    assert ap.st[RID]["snooze_until"] > time.time() and not ap.st[RID]["done"]
    ap.st[RID]["snooze_until"] = time.time() - 1                    # the delay is over
    await ap.repost(RID, {"tool": "Bash", "input": {"command": "ls"}, "session": "", "always_rule": ""})
    assert bot.rest.sent[-1]["components"][0]["components"][0]["custom_id"] == f"ap:y:{RID}"
    assert ap.st[RID]["message"] == bot.rest.sent[-1]["id"] and ap.st[RID]["snooze_until"] == 0


async def test_card_survives_a_restart_without_a_second_post(tmp_path):
    """Redémarrage : prcards est dans state.json, le poller ne reposte pas la carte déjà là."""
    bot = make_bot(tmp_path)
    await post_card(bot)
    assert len(bot.rest.sent) == 1
    bot2 = make_bot(tmp_path)                                         # nouveau processus, même state.json
    await bot2.prcards.tick()
    assert bot2.rest.sent == []
    assert f"{REPO}#7" in bot2.store.data["prcards"]



async def test_every_confirmed_click_gets_a_visible_answer(tmp_path):
    """Régression : après « Oui, confirmer », le clic n'avait qu'un accusé muet ; la réponse n'allait qu'à la carte."""
    bot = make_bot(tmp_path)
    tm, tr = await post_card(bot)
    bot.gh.pr["labels"] = [{"name": "major"}]                        # la carte devient périmée : refus final
    await bot._on_interaction(inter(f"dc:{tm}:go"))
    await bot._on_interaction(inter(f"dc:{tm}:ok", iid="I2"))
    assert len(bot.rest.followups) == 1 and bot.rest.followups[0]    # réponse visible au cliqueur, éditée en place
    assert "major" not in bot.rest.followups[0] and bot.rest.edits[-1]["components"] == []  # carte sans bouton
    await bot._on_interaction(inter(f"dc:{tr}:go", iid="I3"))        # jeton de la même carte : révoqué, réponse visible
    assert bot.rest.responses[-1]["kind"] == 4 and bot.rest.responses[-1]["ephemeral"]
    assert bot.rest.responses[-1]["content"]
    bot.gh.pr["labels"] = []
    bot.gh.pr["statusCheckRollup"] = []
    tm2, _ = await post_card(bot)                                    # CI absente : la raison est dite en clair
    await bot._on_interaction(inter(f"dc:{tm2}:go", iid="I5"))
    await bot._on_interaction(inter(f"dc:{tm2}:ok", iid="I6"))
    assert "aucune CI verte" in bot.rest.followups[-1] and "aucune" != bot.rest.followups[-1].split(": ")[-1]


async def test_card_is_short_and_in_french(tmp_path):
    """Carte : titre en grand, auteur, CI, taille, risque ; pas de champs ; texte en français."""
    bot = make_bot(tmp_path, pr(additions=120, deletions=30, changedFiles=4, baseRefName="main"))
    bot.prcards.steward().P["owner_approval_required"]["protected_bases"] = [f"{REPO}:main"]
    await post_card(bot)
    e = bot.rest.sent[-1]["embeds"][0]
    d = e["description"]
    assert "fields" not in e and d.startswith("## Corriger le rendu")
    assert "**Auteur** : claude" in d and "**CI** : verte" in d and "+120 −30 dans 4 fichier(s)" in d
    assert "**Risque** : élevé" in d and "protégée" in d
    assert REPO in e["title"] and "n°7" in e["title"]


async def test_risk_levels():
    r = prcards.PrCards.risk
    assert r(["PR tierce (x)"], {})[0] == "mid" and r(["PR majeure"], {})[0] == "high"
    assert r(["autre"], {"additions": 400, "deletions": 200})[0] == "mid" and r(["autre"], {})[0] == "low"


async def test_card_goes_to_the_pr_channel_of_the_layout(tmp_path):
    bot = make_bot(tmp_path, cfg={"pr_channel": ""})
    bot.lay["prs"] = "PR"
    await bot.prcards.tick()
    assert bot.rest.sent[-1]["channel"] == "PR"
