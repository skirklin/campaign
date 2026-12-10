"""The spell catalog: the SRD's spells and a campaign's own, which sheets name."""

import json

import pytest
from fastapi.testclient import TestClient

from campaign.charsheet import CharacterSheet, ClassLevel, FileSpell, FullSheet, SpellInfo
from campaign.db import Store
from campaign.spells import Catalog, SpellError, casting
from campaign.tools import ToolContext, build_tools
from campaign.web import create_app

BARBS = SpellInfo(name="Silvery Barbs", level=1, school="Enchantment", casting_time="1 reaction", range="60 feet",
                  components="V", duration="Instantaneous", description="Silvery sparkles.", classes=["Wizard", "Bard"])


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def test_a_sheet_names_its_spells_and_the_catalog_says_what_they_are(store):
    camp = store.create_campaign("Odyssey", "dm")
    catalog = Catalog(store, camp.id)
    # The SRD's are there from the start, under the names the Player's Handbook gives them too.
    assert catalog.get("Fireball").level == 3 and catalog.origin("Fireball") == "srd"
    assert catalog.get("Tasha's Hideous Laughter").name == "Hideous Laughter"
    assert catalog.get("Silvery Barbs") is None

    written = FullSheet(name="Elysia", spells=[
        FileSpell(name="Fireball", level=3, description="D&D Beyond's words", notes="big boom"),
        FileSpell(name="Silvery Barbs", **BARBS.model_dump(exclude={"name"}), prepared=False),
        FileSpell(name="Tasha's Hideous Laughter")])
    sheet = catalog.take(written, user_id=None)
    assert [sp.model_dump() for sp in sheet.spells][:2] == [
        {"name": "Fireball", "prepared": True, "source": "", "spends": "", "notes": "big boom"},
        {"name": "Silvery Barbs", "prepared": False, "source": "", "spends": "", "notes": ""}]
    assert catalog.origin("Silvery Barbs") == "campaign" and catalog.get("Silvery Barbs") == BARBS  # it joined
    assert "D&D Beyond" not in catalog.get("Fireball").description  # the catalog's spell is the catalog's
    resolved = catalog.resolve(sheet)
    assert resolved["Tasha's Hideous Laughter"].name == "Hideous Laughter" and resolved["Silvery Barbs"].level == 1
    # Written back out in full, for a file that goes elsewhere.
    assert {sp.name: sp.level for sp in catalog.file_spells(sheet)} == {
        "Fireball": 3, "Silvery Barbs": 1, "Tasha's Hideous Laughter": 1}

    # Read again from D&D Beyond, which says whose spell it was: the campaign's own learns another list.
    catalog.take(FullSheet(name="Elysia", spells=[FileSpell(name="Silvery Barbs", level=1, classes=["Sorcerer"])]))
    assert catalog.get("Silvery Barbs").classes == ["Bard", "Sorcerer", "Wizard"]

    # A spell nobody has said anything about is refused, and nothing is added.
    with pytest.raises(SpellError, match="Chaos Bolt isn't in the campaign's spell catalog"):
        catalog.take(FullSheet(name="X", spells=[FileSpell(name="Chaos Bolt"),
                                                  FileSpell(name="Toll the Dead", level=0)]))
    assert catalog.get("Toll the Dead") is None

    # Each campaign has its own.
    other = store.create_campaign("Avernus", "dm")
    assert Catalog(store, other.id).get("Silvery Barbs") is None


def test_a_campaign_words_spells_its_own_way_and_renames_its_own(store):
    camp = store.create_campaign("Odyssey", "dm")
    catalog = Catalog(store, camp.id)
    catalog.define(BARBS)
    hero = store.create_character({"name": "Elysia", "spells": [{"name": "Silvery Barbs"}, {"name": "Shield"}]}, camp.id)

    # Its own wording of an SRD spell stands for the SRD's, until it's taken out again.
    shield = catalog.get("Shield").model_copy(update={"description": "In Thylea, +4 to AC."})
    catalog.define(shield, replacing="Shield")
    assert catalog.get("Shield").description == "In Thylea, +4 to AC." and catalog.origin("Shield") == "changed"
    with pytest.raises(SpellError, match="keeps its name"):
        catalog.define(shield.model_copy(update={"name": "Big Shield"}), replacing="Shield")
    assert "SRD's Shield stands again" in catalog.forget("Shield")
    assert catalog.origin("Shield") == "srd"

    # Renaming one of its own follows it onto the sheets that have it.
    catalog.define(BARBS.model_copy(update={"name": "Silver Barbs"}), replacing="Silvery Barbs")
    assert [sp["name"] for sp in store.character(hero)["sheet"]["spells"]] == ["Silver Barbs", "Shield"]
    assert catalog.get("Silvery Barbs") is None and catalog.casters("Silver Barbs") == ["Elysia"]
    with pytest.raises(SpellError, match="Elysia has Silver Barbs"):
        catalog.forget("Silver Barbs")  # someone casts it
    with pytest.raises(SpellError, match="already a spell called Fireball"):
        catalog.define(BARBS.model_copy(update={"name": "Fireball"}), replacing="Silver Barbs")

    # Search: by name, then by what it does, on a class's list and of a level.
    assert [s["name"] for s in catalog.search("fire", "Wizard", 3)][0] == "Fireball"  # by name, then by text
    assert "Silver Barbs" in [s["name"] for s in catalog.search("sparkles")]
    assert all("Cleric" in s["classes"] and s["level"] == 0 for s in catalog.search(cls="Cleric", level=0))


def sheet(*classes, **scores):
    return CharacterSheet(name="X", classes=[ClassLevel(name=n, level=lvl, subclass=sub) for n, lvl, sub in classes],
                          abilities={a: 10 for a in ("str", "dex", "con", "int", "wis", "cha")} | scores)


def test_what_each_class_can_choose():
    [wizard] = casting(sheet(("Wizard", 5, ""), int=16))
    assert (wizard["list"], wizard["max_level"], wizard["cantrips"], wizard["known"], wizard["prepares"],
            wizard["prepared"]) == ("Wizard", 3, 4, None, "spellbook", 8)
    [warlock] = casting(sheet(("Warlock", 5, "")))
    assert (warlock["max_level"], warlock["cantrips"], warlock["known"], warlock["prepared"]) == (3, 3, 6, None)
    paladin, ranger = casting(sheet(("Paladin", 2, ""), ("Ranger", 1, ""), cha=14))
    assert (paladin["max_level"], paladin["prepares"], paladin["prepared"]) == (1, "list", 3)
    assert (ranger["max_level"], ranger["known"]) == (0, 0)  # rangers cast from 2nd level
    [knight] = casting(sheet(("Fighter", 7, "Eldritch Knight")))
    assert (knight["list"], knight["max_level"], knight["cantrips"], knight["known"]) == ("Wizard", 2, 2, 5)
    assert casting(sheet(("Fighter", 7, "Champion"))) == []


def test_the_assistant_reads_and_adds_to_the_catalog(store):
    camp = store.create_campaign("Odyssey", "dm")
    tools = {t.__name__: t for t in build_tools(ToolContext(store, camp))}
    assert json.loads(tools["spells"]("Fireball"))["level"] == 3
    assert "define_spell" in tools["spells"]("Silvery Barbs") or "No spell" in tools["spells"]("Silvery Barbs")
    assert "is in the catalog (campaign)" in tools["define_spell"](BARBS)
    assert json.loads(tools["spells"]("Silvery Barbs"))["origin"] == "campaign"

    # A sheet's spells name the catalog's; one it lacks needs saying what it is.
    assert "Updated" in tools["update_character"]("Elysia", {"classes": [{"name": "Wizard", "level": 3}],
                                                             "spells": [{"name": "Silvery Barbs"}]}, "new")
    assert "Rejected: Chaos Bolt" in tools["update_character"]("Elysia", {"spells": [{"name": "Chaos Bolt"}]}, "x")
    assert "Updated" in tools["update_character"](
        "Elysia", {"spells": [{"name": "Chaos Bolt", "level": 1, "school": "Evocation"}]}, "learned it")
    read = json.loads(tools["get_character"]("Elysia"))
    assert read["sheet"]["spells"][0].items() >= {"name": "Chaos Bolt", "level": 1, "school": "Evocation"}.items()
    assert read["spellcasting"][0]["max_level"] == 2


def test_the_catalog_over_the_web(tmp_path):
    with TestClient(create_app(tmp_path / "web.db")) as client:
        client.post("/api/campaigns", json={"name": "Odyssey"})
        client.post("/api/campaigns", json={"name": "Avernus"})
        everything = client.get("/api/campaigns/odyssey/spells").json()
        assert len(everything["spells"]) > 300 and "description" not in everything["spells"][0]
        assert client.get("/api/campaigns/odyssey/spells/Fireball").json()["origin"] == "srd"

        # A new spell; then one already there is a change, not a new one.
        r = client.put("/api/campaigns/odyssey/spells", json={"spell": BARBS.model_dump()})
        assert r.status_code == 200 and r.json()["origin"] == "campaign" and r.json()["can_edit"]
        assert client.put("/api/campaigns/odyssey/spells", json={"spell": BARBS.model_dump()}).status_code == 409
        changed = BARBS.model_copy(update={"range": "90 feet"}).model_dump()
        assert client.put("/api/campaigns/odyssey/spells",
                          json={"spell": changed, "replacing": "Silvery Barbs"}).json()["range"] == "90 feet"

        # The sheet names its spells; what they are comes with it.
        cid = client.post("/api/characters", json={"name": "Elysia", "campaign": "odyssey"}).json()["id"]
        r = client.get(f"/api/characters/{cid}").json()
        sheet = r["sheet"] | {"classes": [{"name": "Bard", "level": 3, "subclass": ""}],
                              "spells": [{"name": "Silvery Barbs"}, {"name": "Healing Word", "prepared": True}]}
        r = client.put(f"/api/characters/{cid}", json={"sheet": sheet, "reason": "chose spells"}).json()
        assert r["spells"]["Healing Word"]["level"] == 1 and r["spells"]["Silvery Barbs"]["range"] == "90 feet"
        assert r["spellcasting"][0].items() >= {"list": "Bard", "max_level": 2, "cantrips": 2, "known": 6}.items()
        bad = client.put(f"/api/characters/{cid}", json={"sheet": sheet | {"spells": [{"name": "Chaos Bolt"}]}})
        assert bad.status_code == 422 and "Chaos Bolt" in bad.json()["detail"]
        assert "Elysia" in client.get("/api/campaigns/odyssey/spells/Silvery Barbs").json()["casters"]
        assert client.delete("/api/campaigns/odyssey/spells/Silvery Barbs").status_code == 422  # she has it

        # The file says what each spell is, so a copy brings the campaign's own along.
        exported = client.get(f"/api/characters/{cid}/export").json()
        assert {s["name"]: s["level"] for s in exported["spells"]} == {"Silvery Barbs": 1, "Healing Word": 1}
        assert client.post(f"/api/characters/{cid}/copy", json={"campaign": "avernus"}).status_code == 201
        assert client.get("/api/campaigns/avernus/spells/Silvery Barbs").json()["range"] == "90 feet"
