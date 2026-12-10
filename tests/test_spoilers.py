"""A player's campaign gives away nothing the party hasn't learned: not through any tool, its
previews, its counts, or its error messages.

Everything the party doesn't know below has "Qx" in it (names, aliases, facts, values, the book's
text), and every tool runs in a player's view of it; nothing it says may have "Qx" in it, unless
the call itself said it.
"""

import json
from dataclasses import replace

import pytest

from campaign import dndbeyond
from campaign.charsheet import CharacterFile, SpellInfo
from campaign.db import Store
from campaign.inventory import Inventory
from campaign.tools import ToolContext, build_tools
from campaign.world import World

MARK = "qx"

BOOK = [
    {"name": "Lutheria", "kind": "faction", "aliases": ["Qx Sydon", "Qx the Lord of Storms"],
     "summary": "Qx A storm cult that serves the titan.", "facts": ["Qx Its priests are the titan's eyes"], "pages": [1]},
    {"name": "Lutheria", "kind": "lore", "aliases": ["Qx the drowned name"], "summary": "Qx The titan's true name.",
     "pages": [1]},
    {"name": "Ireena", "kind": "npc", "aliases": ["Qx Tatyana"], "summary": "Qx Tatyana reborn.",
     "facts": ["Qx Strahd has bitten her twice", "Ireena wears a silver locket"], "treasure": ["Qx a gold ring"],
     "pages": [2]},
    {"name": "Ireena Kolyana", "kind": "npc", "aliases": ["Qx the bride"], "summary": "Qx Strahd's chosen bride.",
     "pages": [2]},
    {"name": "Qx Vault", "kind": "location", "aliases": ["Qx the vault"], "summary": "Qx Where the titan sleeps.",
     "treasure": ["Qx 900 gp"], "pages": [3]},
]


class Scenario:
    """A player's campaign the DM has written secrets into, and the ids to call tools with."""

    def __init__(self):
        self.store = store = Store(":memory:")
        self.camp = store.create_campaign("Odyssey", "player")
        dm = self.dm = World(store, replace(self.camp, role="dm"))
        src = store.add_source(self.camp, "Book", "module",
                               [{"heading": "Qx Vault", "text": "Qx the vault holds the titan", "page": 1}], dm_only=True)
        dm.apply_book(src, BOOK, key="v1")
        runs = {}
        for n in (1, 2, 3):
            store.upsert_session(self.camp, n, title=f"Night {n}")
            runs[n] = dm.start_run("ingest", session=n)

        def entity(name, kind):
            return store.conn.execute("SELECT id FROM entities WHERE name = ? AND kind = ?", (name, kind)).fetchone()[0]

        self.faction, self.lore = entity("Lutheria", "faction"), entity("Lutheria", "lore")
        self.ireena, self.kolyana = entity("Ireena", "npc"), entity("Ireena Kolyana", "npc")
        self.vault = entity("Qx Vault", "location")
        # What the party knows.
        dm.record(self.faction, "Lutheria rules the city", runs[1], 1)
        dm.record(self.ireena, "Ireena travels with the party", runs[1], 1, attribute="location", value="with the party")
        dm.record(self.kolyana, "Ireena Kolyana is the burgomaster's daughter", runs[1], 1)
        self.locket = self.book_fact(self.ireena, "Ireena wears a silver locket")
        dm.party_learned(self.locket, 2)  # learned in session 2
        self.event = dm.add_event("The party met Ireena.", 1, runs[1], [self.ireena])
        quest = dm.ensure_entity("Escort Ireena", "quest")["id"]
        dm.record(quest, "The party must escort Ireena to safety", runs[1], 1, attribute="status", value="active")
        # What the DM keeps from them, written in play.
        self.secret = dm.record(self.ireena, "Qx Ireena is promised to Strahd", runs[2], 2, party_knows=False)["id"]
        dm.record(self.ireena, "Qx sworn to the titan", runs[1], 1, attribute="allegiance", value="Qx titan",
                  party_knows=False)
        dm.record(self.ireena, "Qx Ireena died", runs[3], 3, attribute="status", value="Dead", party_knows=False)
        self.ended = dm.record(self.kolyana, "Qx hiding in the crypt", runs[1], 1, party_knows=False)["id"]
        dm.end_fact(self.ended, runs[2], 2)  # true 1-2: moving session 2 before 1 would end it before it began
        dm.add_alias(self.ireena, "Qx the vampire's bride", runs[2], None)
        self.spy = dm.ensure_entity("Qx Spy", "npc")["id"]
        dm.record(self.spy, "Qx The spy reports to Strahd", runs[2], 2, party_knows=False)
        # Two current values of one attribute, and dates gone wrong, both secret.
        store.conn.execute("INSERT INTO facts (campaign_id, entity_id, attribute, value, statement, valid_from,"
                           " valid_to, run_id, created_at) VALUES (?, ?, 'allegiance', 'Qx sea', 'Qx sworn to the sea',"
                           " 2, NULL, ?, '')", (self.camp.id, self.ireena, runs[2]))
        store.conn.execute("INSERT INTO facts (campaign_id, entity_id, statement, valid_from, valid_to, run_id,"
                           " created_at) VALUES (?, ?, 'Qx backwards', 3, 1, ?, '')", (self.camp.id, self.kolyana, runs[3]))
        store.conn.commit()
        store.create_character({"name": "Bram"}, campaign_id=self.camp.id)
        self.tools("dm")["add_items"]([{"name": "Rope"}], "bought it")
        self.holding = Inventory(store, self.camp).holdings(None)[0]["id"]

    def book_fact(self, entity_id, statement):
        return self.store.conn.execute("SELECT id FROM facts WHERE entity_id = ? AND statement = ?",
                                       (entity_id, statement)).fetchone()[0]

    def tools(self, role="player"):
        camp = replace(self.camp, role=role)
        return {f.__name__: f for f in build_tools(ToolContext(self.store, camp))}


def calls(s: Scenario) -> dict[str, list[dict]]:
    """Every tool, called the ways that could give a secret away."""
    names = ["Ireena", "Ireena Kolyana", "Lutheria", f"#{s.ireena}", f"#{s.vault}", f"#{s.spy}", f"#{s.lore}"]
    return {
        "list_sources": [{}],
        "outline": [{}, {"section_id": 1}],
        "search_reference": [{"query": "vault titan"}],
        "read_reference": [{"chunk_id": 1}],
        "read_pages": [{"source": "Book", "first_page": 1, "last_page": 3}],
        "lookup": [{"name": n} for n in names + ["storm", "titan", "bride", "Strahd"]]
                  + [{"name": "Ireena", "as_of_session": 3}],
        "hidden_facts": [{"entity": n} for n in names],
        "find_entities": [{}, {"kind": "npc"}, {"kind": "lore"}, {"query": "titan"}, {"query": "Spy"},
                          {"query": "Strahd"}, {"in_play_only": True}],
        "timeline": [{"name": n} for n in names],
        "check_consistency": [{}],
        "stat_block": [{"name": n} for n in names],
        "rules": [{"name": "fire resistance"}],
        "spells": [{"name": "light"}],
        "treasure": [{"place": n} for n in names],
        "roll_table": [{"name": ""}],
        "list_sessions": [{}],
        "recent_journal": [{}],
        "get_character": [{"name": "Bram"}, {"name": "Nobody"}],
        "inventory": [{}],
        "add_recap": [{"title": "Earlier", "summary": "Before it all.", "before": 1}],
        "move_session": [{"number": 2, "before": 1}],
        "edit_session": [{"number": 1, "title": "The first night"}],
        "delete_session": [{"number": 2}, {"number": 2, "confirm": True}],
        "record_fact": [{"entity": "Ireena", "statement": "Ireena is tired", "attribute": "allegiance", "value": "party"},
                        {"entity": "Lutheria", "statement": "Lutheria taxes the docks"},
                        {"entity": f"#{s.vault}", "statement": "A place", "kind": "location"},
                        {"entity": "Mira", "statement": "Mira sells fish", "kind": "npc"}],
        "end_fact": [{"fact_id": s.secret}],
        "retract_fact": [{"fact_id": s.secret}],
        "edit_fact": [{"fact_id": s.secret, "statement": "Reworded"}],
        "keep_from_party": [{"fact_id": s.secret}],
        "party_learned": [{"fact_id": s.locket, "session": 1}],
        "move_fact": [{"fact_id": s.secret, "to": "Ireena Kolyana"}, {"fact_id": s.secret, "to": f"#{s.spy}"}],
        "merge_entities": [{"keep": "Ireena", "merge": "Ireena Kolyana"},
                           {"keep": "Ireena", "merge": f"#{s.spy}"},
                           {"keep": "Ireena", "merge": "Ireena Kolyana", "confirm": True}],
        "add_journal_entry": [{"text": "Ireena sang.", "entities": ["Ireena", "Lutheria"]}],
        "move_journal_entry": [{"event_id": s.event, "session": 2}],
        "delete_journal_entry": [{"event_id": s.event}],
        "edit_journal_entry": [{"event_id": s.event, "entities": ["Ireena Kolyana", f"#{s.spy}"]}],
        "set_alias": [{"entity": "Ireena", "alias": "the singer"}, {"entity": f"#{s.spy}", "alias": "x"}],
        "remove_alias": [{"entity": "Ireena", "alias": "the singer"}, {"entity": "Lutheria", "alias": "Sydon"}],
        "rename_entity": [{"entity": "Ireena Kolyana", "name": "Ireena K."}, {"entity": f"#{s.spy}", "name": "y"}],
        "delete_entity": [{"entity": "Ireena"}, {"entity": f"#{s.spy}"}, {"entity": f"#{s.vault}"}],
        "update_character": [{"name": "Bram", "patch": {"hp": {"base": 10, "current": 9}}, "reason": "a scratch"}],
        "create_character": [{"sheet": CharacterFile.model_validate({"name": "Cass"})}],
        "add_party_member": [{"name": "Dora"}],
        "refresh_from_dndbeyond": [{"name": "Bram"}],
        "add_items": [{"items": [{"name": "Lantern"}], "reason": "found it", "holder": "Ireena"}],
        "change_item": [{"item_id": s.holding, "reason": "frayed", "name": "Old rope"}],
        "give_item": [{"item_id": s.holding, "to": "Ireena"}, {"item_id": s.holding, "to": f"#{s.spy}"}],
        "sell_item": [{"item_id": s.holding, "price": {"gp": 1}}],
        "change_coin": [{"holder": "party", "change": {"gp": 5}, "reason": "loot"}],
        "link_item": [{"item_id": s.holding, "world_item": "Ireena"}],
        "split_party_coin": [{}],
        "define_item": [{"name": "Rope", "value_gp": 1}],
        "define_spell": [{"spell": SpellInfo(name="Sea Song", level=1, classes=["Bard"])}],
    }


def player_tool_names():
    return sorted(Scenario().tools())


def test_every_player_tool_is_checked():
    s = Scenario()
    assert set(s.tools()) == set(calls(s)), "a new tool needs calls in test_spoilers.calls"


@pytest.mark.parametrize("name", player_tool_names())
def test_a_tool_says_nothing_the_party_hasnt_learned(name, monkeypatch):
    def offline(url):
        raise dndbeyond.DndBeyondError("offline")

    monkeypatch.setattr(dndbeyond, "fetch", offline)
    s = Scenario()
    tool = s.tools()[name]
    for kwargs in calls(s)[name]:
        out = tool(**kwargs)
        assert MARK not in out.lower(), f"{name}({kwargs}) gave away a secret:\n{out}"


def test_the_scenario_has_secrets_to_give_away():
    s = Scenario()
    dm = s.tools("dm")
    assert MARK in dm["lookup"]("Ireena").lower()
    assert MARK in dm["merge_entities"]("Ireena", "Ireena Kolyana").lower()
    assert MARK in dm["find_entities"](query="titan").lower()
    found = json.loads(dm["check_consistency"]())
    assert found["several_current"] and found["bad_dates"] and found["quests_with_the_dead"]


def test_hidden_names_and_entities_dont_answer_a_player():
    s = Scenario()
    t = s.tools()
    assert t["lookup"]("Qx Tatyana").startswith("No match")
    assert t["lookup"](f"#{s.vault}").startswith("No match")
    # "Lutheria" is a faction the party knows and lore they don't: no question which is meant.
    assert json.loads(t["lookup"]("Lutheria"))[0]["kind"] == "faction" and len(json.loads(t["lookup"]("Lutheria"))) == 1
    assert "Lutheria rules the city" in t["timeline"]("Lutheria")
    # A secret name can't be taken away by a player, nor its existence confirmed.
    assert "has no alias" in t["remove_alias"]("Lutheria", "Qx Sydon")
    assert s.store.conn.execute("SELECT 1 FROM aliases WHERE alias = 'Qx Sydon'").fetchone()
    assert t["delete_entity"](f"#{s.spy}").startswith("No entity") and s.dm.entity(s.spy)
    assert t["delete_entity"]("Qx Vault").startswith("No entity") and s.dm.entity(s.vault)
    assert "Qx Spy" not in t["find_entities"](kind="npc")
    # A player writing about something only the DM knows of writes about that very thing.
    t["record_fact"]("Qx Vault", "We heard of a vault", kind="location")
    assert s.store.conn.execute("SELECT count(*) FROM entities WHERE name = 'Qx Vault'").fetchone()[0] == 1


def test_a_merge_preview_counts_only_what_the_party_knows():
    s = Scenario()
    preview = s.tools()["merge_entities"]("Ireena", "Ireena Kolyana")
    assert "the 1 facts the party knows" in preview and "anything the party hasn't learned about it" in preview
    dm = s.tools("dm")["merge_entities"]("Ireena", "Ireena Kolyana")
    assert "names the party doesn't know: 'Qx the bride'" in dm and "the party doesn't know)" in dm


def test_delete_session_lists_what_it_puts_back():
    s = Scenario()
    dm = s.tools("dm")["delete_session"](2)
    assert f"fact {s.ended} about Ireena Kolyana (#{s.kolyana}): Qx hiding in the crypt (current again)" in dm
    assert f"fact {s.locket} about Ireena (#{s.ireena}): Ireena wears a silver locket" in dm
    assert "'Qx the vampire's bride'" not in dm  # never known, so nothing to forget
    player = s.tools()["delete_session"](2, confirm=True)
    assert f"fact {s.locket} about Ireena (#{s.ireena})" in player and "silver locket" not in player
    assert str(s.ended) not in player.split("dated to it")[1]
