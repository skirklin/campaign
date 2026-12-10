import json
from pathlib import Path

import pymupdf
import pytest

from campaign.charsheet import Attack, Bonus, CharacterFile, CharacterSheet, Damage, Item, ItemMechanics, Status, merge_patch, rest
from campaign.inventory import Inventory, InventoryError
from campaign.db import Store
from campaign.ingest import chunk_file, chunk_markdown
from campaign.tools import ToolContext, build_tools

EXAMPLE = Path(__file__).parent.parent / "examples" / "character.json"


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def tools(store, slug, **kw):
    return {f.__name__: f for f in build_tools(ToolContext(store, store.campaign(slug), **kw))}


def make_pdf(path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Death House", fontsize=20)
    page.insert_text((72, 110), "The children Rose and Thorn wait outside the gate.", fontsize=10)
    page = doc.new_page()
    page.insert_text((72, 72), "Grick", fontsize=16)
    page.insert_text((72, 110), "Armor Class 14 (natural armor). Hit Points 27 (6d8).", fontsize=10)
    doc.set_toc([[1, "Chapter 1: Death House", 1], [1, "Appendix: Monsters", 2]])
    doc.save(path)


def test_pdf_chunks_follow_headings_and_outline(tmp_path):
    pdf = tmp_path / "module.pdf"
    make_pdf(pdf)
    chunks = chunk_file(pdf)
    assert [c["page"] for c in chunks] == [1, 2]
    assert chunks[0]["heading"] == "Chapter 1: Death House > Death House"
    assert chunks[1]["heading"] == "Appendix: Monsters > Grick"
    assert "Hit Points 27" in chunks[1]["text"]


def test_markdown_heading_trail():
    chunks = chunk_markdown("# Barovia\nmist\n## Village\nsquare\n## Tser Pool\ncamp\n")
    assert [c["heading"] for c in chunks] == ["Barovia", "Barovia > Village", "Barovia > Tser Pool"]


def test_search_and_spoiler_filter(store, tmp_path):
    pdf = tmp_path / "m.pdf"
    make_pdf(pdf)
    dm = store.create_campaign("Strahd DM", "dm")
    pl = store.create_campaign("Strahd Player", "player")
    for c in (dm, pl):
        store.add_source(c, "CoS", "module", chunk_file(pdf), dm_only=True)
        store.add_source(c, "My notes", "notes", chunk_markdown("# Grick\nwe fought one in the cellar"))
    dm_hits = store.search(dm, "grick hit points")
    assert dm_hits[0]["source"] == "CoS" and dm_hits[0]["page"] == 2
    assert {h["source"] for h in store.search(pl, "grick")} == {"My notes"}
    assert store.read_chunks(pl, dm_hits[0]["id"]) == []
    # punctuation in queries must not break FTS
    assert store.search(dm, "Rose's \"gate\" (AND)")


def test_read_only_tools_exclude_writers(store):
    store.create_campaign("RO", "dm")
    names = {f.__name__ for f in build_tools(ToolContext(store, store.campaign("ro")), writable=False)}
    assert "record_fact" not in names and "search_reference" in names and "lookup" in names


def test_character_sheet_derived_and_patch(store):
    store.create_campaign("Chars", "player")
    file = CharacterFile.model_validate_json(EXAMPLE.read_text())
    sheet = file.sheet()
    d = file.worn().derived()
    assert d["proficiency_bonus"] == 2 and d["ac"]["total"] == 18  # the shield counts while it's equipped
    assert d["saves"]["wis"]["total"] == 5 and d["skills"]["insight"]["total"] == 5
    assert d["spell_save_dc"]["total"] == 13 and d["passive_perception"]["total"] == 13

    t = tools(store, "chars")
    t["update_character"](name=sheet.name, patch=sheet.model_dump(), reason="import")
    assert "Rejected" in t["update_character"](name=sheet.name, patch={"currency": {"gp": 5}}, reason="bad")
    assert "Updated" in t["update_character"](name=sheet.name, patch={"hp": {"current": 10}}, reason="ghoul")
    assert "Rejected" in t["update_character"](name=sheet.name, patch={"hp": {"current": "lots"}}, reason="bad")
    saved = json.loads(t["get_character"](name=sheet.name))
    assert saved["sheet"]["hp"] == {"base": 18, "current": 10, "temp": 0} and saved["derived"]["hp_max"]["total"] == 27
    character_id = store.find_character(sheet.name)["id"]
    assert [r["reason"] for r in store.character_log(character_id)][:2] == ["ghoul", "import"]


def parts(value):
    return {p["label"]: p["value"] for p in value["parts"]}


def test_numbers_follow_the_character():
    """Numbers are kept as parts: change a score or a level and everything built on it moves."""
    sheet = CharacterFile.model_validate_json(EXAMPLE.read_text()).worn()
    d = sheet.derived()
    assert d["attacks"][0]["to_hit"]["total"] == 4 and d["attacks"][0]["text"] == "1d8+2 bludgeoning"
    assert parts(d["ac"]) == {"Chain mail": 16, "Shield": 2}
    assert parts(d["hp_max"]) == {"Hit dice": 18, "CON x 3": 6, "Dwarven Toughness": 3}

    sheet.abilities["str"] = 18  # +2 -> +4
    sheet.abilities["con"] = 17  # +2 -> +3
    sheet.classes[0].level = 5  # proficiency +2 -> +3
    d = sheet.derived()
    assert parts(d["attacks"][0]["to_hit"]) == {"STR": 4, "Proficiency": 3}
    assert d["attacks"][0]["text"] == "1d8+4 bludgeoning"
    assert d["skills"]["athletics"]["total"] == 4 and d["saves"]["wis"]["total"] == 3 + 3
    assert d["spell_save_dc"]["total"] == 8 + 3 + 3
    assert d["hp_max"]["total"] == 18 + 3 * 5 + 5  # CON and Dwarven Toughness both scale with level

    # An item's bonuses count while it's equipped (and attuned, if it needs it).
    sheet.inventory[2].equipped = False  # shield off
    sheet.inventory.append(Item(name="Cloak of protection", equipped=True, requires_attunement=True,
                                bonuses=[Bonus(target="ac", amount=1), Bonus(target="save", amount=1)]))
    assert sheet.worn().derived()["ac"]["total"] == 16
    sheet.inventory[-1].attuned = True
    d = sheet.worn().derived()
    assert parts(d["ac"]) == {"Chain mail": 16, "Cloak of protection": 1}
    assert parts(d["saves"]["dex"]) == {"Cloak of protection": 1}  # DEX +0 isn't listed

    # References in amounts follow the sheet; a switched-off bonus doesn't count.
    sheet.bonuses.append(Bonus(target="initiative", amount="half_prof", source="Jack of all trades"))
    sheet.bonuses.append(Bonus(target="damage:str", amount=2, source="Rage", active=False))
    d = sheet.derived()
    assert d["initiative"]["total"] == 1 and d["attacks"][0]["text"] == "1d8+4 bludgeoning"


def test_attacks_resolve_finesse_spell_and_magic():
    sheet = CharacterSheet(
        name="Vex", classes=[{"name": "Rogue", "level": 1}], abilities={"str": 10, "dex": 16, "int": 14},
        spellcasting_ability="int",
        attacks=[
            Attack(name="Rapier +1", ability="finesse", bonus=1,
                   damage=[Damage(dice="1d8", type="piercing", add_ability=True), Damage(dice="1d6", type="fire")]),
            Attack(name="Fire bolt", ability="spell", damage=[Damage(dice="1d10", type="fire")]),
        ],
    )
    rapier, bolt = sheet.derived()["attacks"]
    assert parts(rapier["to_hit"]) == {"DEX": 3, "Proficiency": 2, "Magic": 1}
    assert rapier["text"] == "1d8+4 piercing + 1d6 fire"
    assert bolt["to_hit"]["total"] == 4 and bolt["text"] == "1d10 fire"


def test_the_party_inventory(store):
    """One list of everything the party owns: claiming, giving and putting back are changes of hands."""
    camp = store.create_campaign("Loot", "dm")
    inv = Inventory(store, camp)
    agrippa = inv.character_holder(store.create_character(CharacterSheet(name="Agrippa").model_dump(), camp.id))
    brannoc = inv.character_holder(store.create_character(CharacterSheet(name="Brannoc").model_dump(), camp.id))
    potions = inv.add("Potion of Healing", 3, reason="the crypt")
    pearl = inv.add("Black pearl", value_gp=1000)
    assert inv.add("potion of healing", 2) == potions and inv.holding(potions)["qty"] == 5  # the same thing stacks

    # Claiming part of a stack splits it; claiming the rest joins the claimed part.
    assert inv.move(potions, agrippa, 2) == "Agrippa took Potion of Healing ×2"
    mine = inv.holdings(agrippa)[0]
    assert mine["qty"] == 2 and inv.holding(potions)["qty"] == 3
    inv.move(potions, agrippa)
    assert [(h["name"], h["qty"]) for h in inv.holdings(agrippa)] == [("Potion of Healing", 5)]
    assert [h["name"] for h in inv.holdings(None)] == ["Black pearl"]
    inv.change(mine["id"], equipped=True)
    assert inv.move(mine["id"], brannoc, 1) == "Agrippa gave Potion of Healing to Brannoc"
    assert not inv.holdings(brannoc)[0]["equipped"]  # it arrives unequipped
    with pytest.raises(InventoryError, match="only 4"):
        inv.move(mine["id"], None, 5)
    vulkan = inv.resolve_holder("Vulkan")  # someone the world didn't know is an NPC now
    inv.move(pearl, vulkan, reason="to set in the trident")
    assert inv.world.entity(vulkan)["kind"] == "npc" and inv.holdings(vulkan)[0]["name"] == "Black pearl"
    assert inv.change(mine["id"], qty=0).startswith("Potion of Healing ×4 gone")

    # Coin: changes, not totals; handing over; sharing the party's purse out evenly.
    inv.coin(None, {"gp": 101, "sp": 3})
    with pytest.raises(InventoryError, match="only has 101 gp"):
        inv.coin(None, {"gp": -102})
    inv.split()
    assert inv.purse(agrippa)["gp"] == 50 and inv.purse(brannoc)["sp"] == 1 and inv.purse(None) == \
        {"cp": 0, "sp": 1, "ep": 0, "gp": 1, "pp": 0}
    inv.give_coin(agrippa, brannoc, {"gp": 10})
    assert inv.purse(brannoc)["gp"] == 60

    overview = inv.overview()
    assert [h["name"] for h in overview["holders"]] == ["The party", "Agrippa", "Brannoc", "Vulkan"]
    assert overview["worth_gp"] == 1000 + 1.1 + 40.1 + 60.1  # the pearl, then each purse
    assert inv.log()[0]["text"] == "Agrippa gave 10 gp to Brannoc"
    assert any("Black pearl" in r["statement"] for r in inv.world.timeline(vulkan))  # on the world's timeline too


def test_items_are_defined_once_and_counted_from_what_is_equipped(store):
    """An item that does something points at its world item's definition; sheets count what's equipped."""
    camp = store.create_campaign("Defs", "dm")
    inv = Inventory(store, camp)
    ch = store.create_character(CharacterSheet(name="Agrippa", ac={"base": 16, "abilities": []}).model_dump(), camp.id)
    agrippa = inv.character_holder(ch)
    cloak = ItemMechanics(requires_attunement=True, bonuses=[Bonus(target="ac", amount=1)], value_gp=500)
    item = inv.define("Cloak of Protection", cloak)
    held = inv.add("cloak of protection", holder_id=agrippa)  # by name, linked to the definition
    assert inv.holding(held)["item"]["id"] == item and inv.holding(held)["value_gp"] == 500
    assert inv.sheet(store.character(ch)).derived()["ac"]["total"] == 16
    inv.change(held, equipped=True, attuned=True)
    assert inv.sheet(store.character(ch)).derived()["ac"]["total"] == 17
    # Fixing the definition fixes it for every copy.
    inv.define("Cloak of Protection", cloak.model_copy(update={"bonuses": [Bonus(target="ac", amount=2)]}))
    assert inv.sheet(store.character(ch)).derived()["ac"]["total"] == 18
    assert inv.world.held_by(item) == [{"holder": "Agrippa", "qty": 1}]

    # A secret definition: the DM's sheet counts it, a player's doesn't, and a player can't overwrite it.
    sword = inv.add("Xiphos sword of magical", holder_id=agrippa)
    secret = inv.define("Sword of Vengeance", ItemMechanics(bonuses=[Bonus(target="attack", amount=-1)]), party_knows=False)
    inv.link(sword, secret)
    inv.change(sword, equipped=True)
    from dataclasses import replace
    player = Inventory(store, replace(camp, role="player"))
    assert player.holding(sword)["item"] == {"id": None, "name": None, "defined": False, "secret": False}
    assert player.holding(sword)["name"] == "Xiphos sword of magical"
    assert inv.holding(sword)["item"]["secret"] and inv.holding(sword)["bonuses"]
    with pytest.raises(InventoryError, match="DM"):
        player.define("Sword of Vengeance", ItemMechanics())
    assert [g.name for g in inv.gear(agrippa)] == ["cloak of protection", "Xiphos sword of magical"]
    assert [g.name for g in player.gear(agrippa)] == ["cloak of protection"]

    # A character file brings its gear in: items that do something get definitions.
    file = CharacterFile.model_validate_json(EXAMPLE.read_text())
    other = store.create_character(file.sheet().model_dump(), camp.id)
    inv.bring_in(inv.character_holder(other), file.inventory, file.currency)
    assert inv.sheet(store.character(other)).derived()["ac"]["total"] == 18  # chain mail 16 + the shield's 2
    shield = next(h for h in inv.holdings(inv.character_holder(other)) if h["name"] == "Shield")
    assert shield["item"]["name"] == "Shield" and inv.purse(inv.character_holder(other))["gp"] == 38
    assert [i.name for i in inv.carried(inv.character_holder(other))] == [i.name for i in file.inventory]


def test_selling(store):
    """A sale is one change: the item leaves the party, its price arrives, and the log names the buyer."""
    camp = store.create_campaign("Market", "dm")
    inv = Inventory(store, camp)
    cid = inv.character_holder(store.create_character(CharacterSheet(name="Cid").model_dump(), camp.id))
    pearl = inv.add("Black pearl", 1, cid, value_gp=500)
    arrows = inv.add("Arrows", 20, cid)
    merchant = inv.resolve_holder("Dimitra the merchant")

    assert inv.sell(pearl, {"gp": 550}, buyer=merchant, reason="haggled") == (
        "Cid sold Black pearl to Dimitra the merchant for 550 gp (haggled)")
    assert [h["name"] for h in inv.holdings(cid)] == ["Arrows"] and inv.holdings(merchant) == []  # theirs now
    assert inv.purse(cid)["gp"] == 550
    sold = inv.log(merchant, everyone=False)[0]  # on the buyer's timeline
    assert "sold Black pearl" in sold["text"]

    # Part of a stack, the price into the party's purse, nobody in particular buying.
    assert inv.sell(arrows, {"sp": 5}, qty=10, to_party=True) == "Cid sold Arrows ×10 for 5 sp, into the party's purse"
    assert inv.holdings(cid)[0]["qty"] == 10 and inv.purse(None)["sp"] == 5 and inv.purse(cid)["sp"] == 0

    for bad, match in [({}, "what it sold for"), ({"gp": -1}, "what it sold for"), ({"gems": 3}, "coins are")]:
        with pytest.raises(InventoryError, match=match):
            inv.sell(arrows, bad)
    with pytest.raises(InventoryError, match="only 10"):
        inv.sell(arrows, {"gp": 1}, qty=11)
    brannoc = inv.character_holder(store.create_character(CharacterSheet(name="Brannoc").model_dump(), camp.id))
    with pytest.raises(InventoryError, match="in the party"):
        inv.sell(arrows, {"gp": 1}, buyer=brannoc)
    assert inv.holdings(cid)[0]["qty"] == 10  # nothing changed


def test_party_inventory_tools(store):
    store.create_campaign("Loot", "dm")
    t = tools(store, "loot")
    t["update_character"](name="Agrippa", patch={}, reason="new")
    assert "Added for the party: Silver mirror, Potion of healing ×2" in t["add_items"](
        items=[{"name": "Silver mirror", "value_gp": 25}, {"name": "Potion of healing", "qty": 2}], reason="the crypt")
    assert "Not done" in t["add_items"](items=[{"qty": 2}], reason="bad")
    assert "+340 gp" in t["change_coin"](holder="party", change={"gp": 340}, reason="the crypt")
    everything = json.loads(t["inventory"]())
    party = everything["holders"][0]
    assert party["purse"] == {"gp": 340} and party["items"][0] == {"id": 1, "name": "Silver mirror", "value_gp": 25}
    assert t["give_item"](item_id=2, to="Agrippa", qty=1) == "Agrippa took Potion of healing"
    assert t["sell_item"](item_id=2, price={"gp": 50}, buyer="Morgantha") == (
        "The party sold Potion of healing to Morgantha for 50 gp")
    assert "Not done" in t["sell_item"](item_id=3, price={"gp": 1}, buyer="party")
    assert "AC" not in t["define_item"](name="Ring of Protection", item_id=1, requires_attunement=True,
                                        bonuses=[{"target": "ac", "amount": 1}], value_gp=3500)
    mirror = json.loads(t["inventory"]())["holders"][0]["items"][0]
    assert mirror["world_item"] == "Ring of Protection" and mirror["requires_attunement"]
    character = json.loads(t["get_character"](name="Agrippa"))
    assert character["carrying"] == [{"id": 3, "name": "Potion of healing"}]


def test_merge_patch():
    assert merge_patch({"a": {"b": 1, "c": 2}, "d": [1]}, {"a": {"b": None, "e": 3}, "d": [2]}) == {
        "a": {"c": 2, "e": 3},
        "d": [2],
    }


def test_statuses_switch_their_bonuses_and_rests_end_them():
    cid = CharacterSheet(
        name="Cid", classes=[{"name": "Barbarian", "level": 7}], abilities={"str": 20},
        attacks=[Attack(name="Greataxe", damage=[Damage(dice="1d12", type="slashing", add_ability=True)])],
        statuses=[Status(name="Rage", resource="Rage")],
        bonuses=[Bonus(target="damage:str", amount=2, source="Rage", during="Rage")],
    )
    assert cid.derived()["attacks"][0]["text"] == "1d12+5 slashing"
    cid.statuses[0].active = True
    assert parts(cid.derived()["attacks"][0]["damage"][0]["bonus"]) == {"STR": 5, "Rage": 2}
    rest(cid, long=False)  # an hour: Rage is long over
    assert not cid.statuses[0].active and cid.derived()["attacks"][0]["text"] == "1d12+5 slashing"


def test_situational_damage_and_dice_that_scale_with_a_class():
    vex = CharacterSheet(
        name="Vex", classes=[{"name": "Rogue", "level": 7}, {"name": "Fighter", "level": 2}], abilities={"dex": 16},
        attacks=[Attack(name="Rapier", ability="finesse", damage=[
            Damage(dice="1d8", type="piercing", add_ability=True),
            Damage(dice="(half_level:rogue)d6", type="piercing", situational="Sneak Attack"),
            Damage(dice="2d6", type="radiant", situational="vs undead")])],
    )
    a = vex.derived()["attacks"][0]
    # Only what always applies is the attack's damage; the rest is offered when rolling.
    assert a["text"] == "1d8+3 piercing (Sneak Attack +4d6 piercing) (vs undead +2d6 radiant)"
    assert [(d["dice"], d["situational"]) for d in a["damage"]] == [
        ("1d8", ""), ("4d6", "Sneak Attack"), ("2d6", "vs undead")]  # rogue 7 of level 9: 4d6
    assert vex.amount("level:fighter") == 2 and vex.amount("half_level") == 5
    with pytest.raises(ValueError):
        Damage(dice="lots of d6")
    with pytest.raises(ValueError):
        Bonus(target="ac", amount="prof:rogue")


def test_items_can_raise_or_set_ability_scores():
    sheet = CharacterFile(name="Cid", classes=[{"name": "Barbarian", "level": 7}], abilities={"str": 17, "cha": 10},
                          skill_proficiencies=["athletics"], inventory=[
        Item(name="Breastplate of Mytros", equipped=True, bonuses=[Bonus(target="score:cha", amount=1)]),
        Item(name="Gauntlets of Ogre Power", equipped=True, bonuses=[Bonus(target="score_set:str", amount=19)]),
    ]).worn()
    d = sheet.derived()
    assert parts(d["scores"]["cha"]) == {"Base": 10, "Breastplate of Mytros": 1} and d["modifiers"]["cha"] == 0
    assert d["scores"]["str"]["total"] == 19 and d["skills"]["athletics"]["total"] == 4 + 3
    sheet.abilities["str"] = 20  # better than the gauntlets: they stop mattering
    assert parts(sheet.derived()["scores"]["str"]) == {"Base": 20}


def test_nicknames_are_world_aliases(store):
    camp = store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    t["update_character"](name="Cid", patch={"nicknames": ["Lycidus"]}, reason="new")
    assert "Cid" in t["get_character"](name="Lycidus")
    from campaign.world import World
    assert World(store, camp).resolve("Lycidus")["name"] == "Cid"


def test_attack_options_apply_to_the_attacks_they_name():
    sheet = CharacterSheet(
        name="Cid", classes=[{"name": "Barbarian", "level": 7}], abilities={"str": 20},
        attacks=[
            Attack(name="Greataxe", range="5 ft", properties=["heavy", "two-handed"],
                   damage=[Damage(dice="1d12", type="slashing", add_ability=True)]),
            Attack(name="Spear", range="20/60 ft", properties=["thrown 20/60", "versatile 1d10"],
                   damage=[Damage(dice="1d8", type="piercing", add_ability=True)]),
            Attack(name="Longbow", range="150/600 ft", properties=["heavy", "ammunition"],
                   damage=[Damage(dice="1d8", type="piercing", add_ability=True),
                           Damage(dice="2d8", type="thunder", situational="Thunderous Shot", spends="Thunderous Shot")]),
            Attack(name="Fire bolt", ability="spell", range="120 ft"),
        ],
        attack_options=[
            {"name": "Reckless Attack", "applies_to": ["str", "melee"], "advantage": "advantage",
             "note": "Attacks against you have advantage until your next turn."},
            {"name": "Great Weapon Master", "applies_to": ["heavy", "melee"], "to_hit": -5, "damage": 10},
            {"name": "Sharpshooter", "applies_to": ["ranged", "weapon"], "to_hit": -5, "damage": "2*prof"},
            {"name": "Bless", "applies_to": []},
        ],
    )
    d = sheet.derived()
    names = [[sheet.attack_options[i].name for i in a["options"]] for a in d["attacks"]]
    assert names == [
        ["Reckless Attack", "Great Weapon Master", "Bless"],  # heavy melee, STR
        ["Reckless Attack", "Sharpshooter", "Bless"],  # thrown: melee and ranged
        ["Sharpshooter", "Bless"],  # ammunition: ranged only
        ["Bless"],  # a spell, not a weapon
    ]
    assert d["attack_options"][1] == {"to_hit": -5, "damage": 10}
    assert d["attack_options"][2] == {"to_hit": -5, "damage": 6}  # 2 x proficiency, which follows the level
    assert d["attacks"][2]["damage"][1]["spends"] == "Thunderous Shot"
    with pytest.raises(ValueError):
        CharacterSheet(name="X", attack_options=[{"name": "Odd", "advantage": "always"}])


def test_statuses_can_say_how_many_rounds_they_last():
    sheet = CharacterSheet(name="Cid", statuses=[{"name": "Rage", "resource": "Rage", "duration": 10}])
    assert sheet.statuses[0].duration == 10
    assert CharacterSheet(name="X", statuses=[{"name": "Bless"}]).statuses[0].duration == 0  # open-ended
    with pytest.raises(ValueError):
        CharacterSheet(name="X", statuses=[{"name": "Odd", "duration": -1}])


def test_markdown_footnotes_travel_with_what_cites_them():
    from campaign.ingest import parse_markdown

    doc = parse_markdown(
        "# Guadaña\n## Hosts\nThey use the _bone knight_[^1] stat block.\n## Games\nA roll[^2] on the table.\n"
        "## Notes\n[^1]: Source: _Eberron: Rising from the Last War_\n[^2]: A d10,\n    or a d20 for big parties.\n"
    )
    text = "\n".join(c["text"] for c in doc.chunks)
    assert "bone knight_ (Source: _Eberron: Rising from the Last War_) stat block" in text
    assert "roll (A d10, or a d20 for big parties.) on the table" in text
    assert "[^" not in text and "]:" not in text


def test_items_are_world_items_by_their_own_name_or_when_someone_says_so(store):
    """The book's aliases are too loose to go by: "+1 arrows" names a quiver, "breastplate" the Breastplate of Mytros."""
    camp = store.create_campaign("Names", "dm")
    world = Inventory(store, camp).world
    run = world.start_run("manual")
    quiver = world.ensure_entity("Quiver of Ten +1 Arrows", "item")["id"]
    world.add_alias(quiver, "+1 Arrows", run)
    shield = world.ensure_entity("Shield of Volkan", "item")["id"]
    world.add_alias(shield, "lion shield", run)
    t = tools(store, "names")
    t["add_items"](items=[{"name": "+1 Arrows", "qty": 20}, {"name": "shield of volkan"},
                          {"name": "Shield w/ Lion Head", "world_item": "lion shield"}], reason="loot")
    items = json.loads(t["inventory"]())["holders"][0]["items"]
    assert [i.get("world_item") for i in items] == [None, "Shield of Volkan", "Shield of Volkan"]
    assert "Not done" in t["add_items"](items=[{"name": "Odd", "world_item": "Nothing like it"}], reason="x")
    assert t["link_item"](item_id=items[0]["id"], world_item="Quiver of Ten +1 Arrows") == "+1 Arrows is Quiver of Ten +1 Arrows."
    assert t["link_item"](item_id=items[0]["id"], world_item=None) == "+1 Arrows is a plain item now."
    assert "world_item" not in json.loads(t["inventory"]())["holders"][0]["items"][0]


def test_recaps_put_past_play_on_the_same_timeline(store):
    """Play before the app (or never recorded) is written up as recaps, and what happened is dated to them."""
    camp = store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    assert t["add_recap"](title="The call", summary="The boar hunt; the Oracle.", covers=3, played="2024") == \
        "Recap 1: The call (about 3 sessions)."
    assert t["add_recap"](title="Estoria", summary="The Great Labors.", covers=15) == "Recap 2: Estoria (about 15 sessions)."
    sessions = json.loads(t["list_sessions"]())
    assert [(s["number"], s["kind"], s["covers"]) for s in sessions] == [(1, "recap", 3), (2, "recap", 15)]

    # Writing up recap 1 after recap 2 exists: dated to it, and a value doesn't end one recorded later.
    t["record_fact"](entity="Versi", kind="npc", statement="Versi is in Estoria.", attribute="location",
                     value="Estoria", session=2)
    t["record_fact"](entity="Versi", statement="Versi is held at the Temple of the Oracle.", attribute="location",
                     value="the Temple of the Oracle", session=1)
    t["add_journal_entry"](text="The party freed Versi.", entities=["Versi"], session=1)
    from campaign.world import World
    world = World(store, camp)
    versi = world.resolve("Versi")["id"]
    assert world.view(versi)["current"] == {"location": "Estoria"}
    assert world.view(versi, as_of=1)["current"] == {"location": "the Temple of the Oracle"}
    assert world.events(session=1)[0]["text"] == "The party freed Versi."
    assert "no session 7" in t["add_journal_entry"](text="Later.", session=7)

    # Rewriting a recap; the next played session comes after them.
    assert t["edit_session"](1, summary="The boar hunt, the Oracle, the prophecy.") == "Session 1 rewritten."
    assert [(x["title"], x["summary"]) for x in json.loads(t["list_sessions"]())][0] == \
        ("The call", "The boar hunt, the Oracle, the prophecy.")
    assert "no session 5" in t["edit_session"](5, title="x")
    assert store.next_ingest_session(camp) == 3


def test_journal_entries_go_where_they_happened(store):
    """Backfilling: an entry written up later goes before ones already there, or moves to its session."""
    store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    t["add_recap"](title="The call", summary="The boar hunt.")
    t["add_recap"](title="Estoria", summary="The Great Labors.")
    t["record_fact"](entity="Versi", kind="npc", statement="Versi is a priestess.", session=1)
    t["record_fact"](entity="Agrippa", kind="pc", statement="Agrippa is a fighter.", session=1)

    def journal(session=None):
        return [(e["session"], e["text"]) for e in json.loads(t["recent_journal"](session=session))]

    first = int(t["add_journal_entry"](text="They hunted the boar.", session=1).split()[2])
    third = int(t["add_journal_entry"](text="They freed Versi.", session=1).split()[2])
    labors = int(t["add_journal_entry"](text="They met the Oracle.", session=2).split()[2])
    assert t["add_journal_entry"](text="They reached the temple.", before=third) == \
        f"Logged event {third + 2} in session 1, just before entry {third}."
    assert journal(1) == [(1, "They hunted the boar."), (1, "They reached the temple."), (1, "They freed Versi.")]
    assert "is in session 1, not 2" in t["add_journal_entry"](text="x", session=2, before=third)
    assert "No journal entry 99" in t["add_journal_entry"](text="x", before=99)

    # Meeting the Oracle was in the first recap, after the boar hunt; then to the end of session 2 again.
    assert t["move_journal_entry"](labors, before=third) == f"Journal entry {labors} is now in session 1, just before entry {third}."
    assert journal() == [(1, "They hunted the boar."), (1, "They reached the temple."), (1, "They met the Oracle."),
                         (1, "They freed Versi.")]
    t["move_journal_entry"](first, session=1)  # to the end of its own session
    assert journal(1)[-1] == (1, "They hunted the boar.")
    t["move_journal_entry"](labors, session=2)
    assert journal(2) == [(2, "They met the Oracle.")]
    assert "can't go before itself" in t["move_journal_entry"](labors, before=labors)
    assert "No journal entry 99" in t["move_journal_entry"](99, session=1)
    assert "no session 7" in t["move_journal_entry"](labors, session=7)

    # Who an entry names can be put right too.
    assert t["edit_journal_entry"](third, entities=["Versi", "Agrippa"]) == f"Journal entry {third} rewritten."
    entry = next(e for e in json.loads(t["recent_journal"]()) if e["id"] == third)
    assert (entry["text"], {e["name"] for e in entry["entities"]}) == ("They freed Versi.", {"Versi", "Agrippa"})
    assert "No entity called 'Nobody'" in t["edit_journal_entry"](third, entities=["Nobody"])
    assert "needs text" in t["edit_journal_entry"](third, text=" ")


def test_sessions_are_put_in_the_order_they_were_played(store):
    """A recap can go before sessions already recorded, and a session can be moved, with all that's dated to it."""
    from campaign.world import World

    camp = store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    world = World(store, camp)
    t["add_recap"](title="The call", summary="The boar hunt.")
    t["add_recap"](title="Estoria", summary="The Great Labors.")
    t["add_recap"](title="Home", summary="Back to Ithaca.")
    t["record_fact"](entity="Versi", kind="npc", statement="Versi is in Estoria.", attribute="location",
                     value="Estoria", session=2)
    t["record_fact"](entity="Versi", statement="Versi is in Ithaca.", attribute="location", value="Ithaca", session=3)
    t["set_alias"](entity="Versi", alias="the priestess", session=2)
    t["add_journal_entry"](text="They reached Estoria.", entities=["Versi"], session=2)
    t["add_items"](items=[{"name": "Golden fleece"}], reason="a labor")  # dated to the latest, session 3

    def numbers():
        return [(x["number"], x["title"]) for x in json.loads(t["list_sessions"]())]

    # The voyage, forgotten, came between the call and Estoria: Estoria and Home move on one.
    assert t["add_recap"](title="The voyage", summary="At sea.", before=2) == \
        "Recap 2: The voyage. Sessions from 2 on are one number later."
    assert numbers() == [(1, "The call"), (2, "The voyage"), (3, "Estoria"), (4, "Home")]
    versi = world.resolve("Versi")["id"]
    assert world.view(versi, as_of=3)["current"] == {"location": "Estoria"}
    assert world.view(versi)["current"] == {"location": "Ithaca"}
    assert [e["session"] for e in world.events()] == [3]
    assert store.conn.execute("SELECT party_knows_from FROM aliases WHERE alias = 'the priestess'").fetchone()[0] == 3
    assert store.conn.execute("SELECT session FROM inventory_log").fetchone()[0] == 4
    assert "no session 9" in t["add_recap"](title="x", summary="x", before=9)

    # The voyage came first of all; the others keep their order.
    assert t["move_session"](2, before=1) == "Moved. Sessions renumbered: 1 is now 2, 2 is now 1."
    assert numbers() == [(1, "The voyage"), (2, "The call"), (3, "Estoria"), (4, "Home")]
    assert t["move_session"](4) == "Session 4 is there already."
    # Home before Estoria would have Versi leave Estoria before arriving: refused, nothing changed.
    refused = t["move_session"](4, before=3)
    assert refused.startswith("Not moved: that would end facts before they began: fact") and "Versi is in Estoria" in refused
    assert numbers() == [(1, "The voyage"), (2, "The call"), (3, "Estoria"), (4, "Home")]
    assert "no session 9" in t["move_session"](9)

    # Not while an ingest is waiting: what it proposes is dated to its session's number.
    job = store.add_job(camp, "ingest", {"session": 5, "blob": "b", "name": "s5.txt", "played_on": None}, None)
    assert f"job {job} (session 5)" in t["move_session"](1, before=3)
    assert "Not added" in t["add_recap"](title="x", summary="x", before=1)
    store.update_job(job, state="cancelled")
    read = store.add_job(camp, "ingest", {"session": 1, "blob": "b", "name": "voyage.txt", "played_on": None}, None)
    store.update_job(read, state="done", result={"session": 1, "review": "applied"})
    t["move_session"](1, before=3)
    assert numbers() == [(1, "The call"), (2, "The voyage"), (3, "Estoria"), (4, "Home")]
    assert store.job(read)["input"]["session"] == store.job(read)["result"]["session"] == 2  # what it read moved
    assert store.job(job)["input"]["session"] == 5  # a session it didn't read keeps its number


def test_a_session_that_shouldnt_be_there_is_deleted_with_what_began_in_it(store):
    """Deleting a session takes back what happened in it, puts back what it ended, and closes the gap."""
    from campaign.world import World

    camp = store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    world = World(store, camp)
    t["add_recap"](title="The call", summary="The boar hunt.")
    t["add_recap"](title="Estoria twice", summary="Written up twice by mistake.")
    t["add_recap"](title="Home", summary="Back to Ithaca.")
    t["record_fact"](entity="Versi", kind="npc", statement="Versi is in Troy.", attribute="location", value="Troy",
                     session=1)
    t["record_fact"](entity="Agrippa", kind="npc", statement="Agrippa is a priest.", session=1, party_knows=False)
    t["record_fact"](entity="Versi", statement="Versi is in Estoria.", attribute="location", value="Estoria", session=2)
    t["record_fact"](entity="Versi", statement="Versi is in Ithaca.", attribute="location", value="Ithaca", session=3)
    t["record_fact"](entity="Dax", kind="npc", statement="Dax is a sailor.", session=2)
    t["set_alias"](entity="Versi", alias="the priestess", session=2)
    priest = world.resolve("Agrippa")["id"]
    t["party_learned"](world.facts(priest)[0]["id"], session=2)
    t["add_journal_entry"](text="They reached Estoria.", entities=["Versi"], session=2)
    t["add_journal_entry"](text="They came home.", session=3)
    t["add_items"](items=[{"name": "Golden fleece"}], reason="a labor")  # dated to session 3

    def numbers():
        return [(x["number"], x["title"]) for x in json.loads(t["list_sessions"]())]

    preview = t["delete_session"](2)
    assert preview.startswith("Nothing deleted yet. Deleting session 2 (Estoria twice) would remove 2 facts,"
                              " 1 journal entries, 0 uploads dated to it;")
    assert "sessions renumbered: 3 is now 2" in preview
    assert numbers() == [(1, "The call"), (2, "Estoria twice"), (3, "Home")]

    done = t["delete_session"](2, confirm=True)
    assert done.startswith("Deleted session 2 (Estoria twice):") and "1 facts it ended are true again" in done
    assert numbers() == [(1, "The call"), (2, "Home")]
    versi = world.resolve("Versi")["id"]
    # Troy holds until Ithaca replaces it, which is now session 2.
    assert world.view(versi, as_of=1)["current"] == {"location": "Troy"}
    assert world.view(versi)["current"] == {"location": "Ithaca"}
    assert [(f["value"], f["valid_from"], f["valid_to"]) for f in world.facts(versi)] == \
        [("Troy", 1, 2), ("Ithaca", 2, None)]
    assert world.resolve("Dax") is None  # nothing else held it
    assert world.facts(priest)[0]["party_knows_from"] is None
    assert store.conn.execute("SELECT party_knows_from FROM aliases WHERE alias = 'the priestess'").fetchone()[0] is None
    assert [(e["session"], e["text"]) for e in world.events()] == [(2, "They came home.")]
    assert store.conn.execute("SELECT session FROM inventory_log").fetchone()[0] == 2

    # The latest goes too, its inventory logged at the session before; there's no session 0 to delete.
    assert "inventory stays" in t["delete_session"](2, confirm=True)
    assert numbers() == [(1, "The call")]
    assert store.conn.execute("SELECT session FROM inventory_log").fetchone()[0] == 1
    assert "no session 0" in t["delete_session"](0)
    assert "no session 9" in t["delete_session"](9)

    job = store.add_job(camp, "ingest", {"session": 2, "blob": "b", "name": "s2.txt", "played_on": None}, None)
    assert f"Not deleted: an ingest is waiting to be read or reviewed: job {job}" in t["delete_session"](1)


def test_tools_for_characters_whose_sheets_are_kept_elsewhere(store):
    camp = store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    assert t["add_party_member"](name="Agrippa", sheet_url="https://www.dndbeyond.com/characters/1").startswith(
        "Added Agrippa")
    assert "already in the party" in t["add_party_member"](name="agrippa")
    got = json.loads(t["get_character"](name="Agrippa"))
    assert got["sheet"] is None and got["sheet_kept_elsewhere"].startswith("https://") and got["carrying"] == []
    assert "kept elsewhere" in t["update_character"](name="Agrippa", patch={"hp": {"current": 3}}, reason="x")
    t["add_items"](items=[{"name": "Shield"}], holder="Agrippa", reason="claimed")
    assert json.loads(t["get_character"](name="Agrippa"))["carrying"][0]["name"] == "Shield"
    # They count toward the party's size; the level comes from the sheets that are here.
    from campaign.encounters import party_of
    assert party_of(store, camp) is None
    t["update_character"](name="Cid", patch={"classes": [{"name": "Barbarian", "level": 7}]}, reason="new")
    assert party_of(store, camp).model_dump() == {"size": 2, "level": 7}


def test_the_dndbeyond_tool(store, monkeypatch):
    from campaign import dndbeyond

    store.create_campaign("Odyssey", "dm")
    t = tools(store, "odyssey")
    t["add_party_member"](name="Agrippa")
    fixture = Path(__file__).parent / "fixtures" / "dndbeyond_character.json"
    monkeypatch.setattr(dndbeyond, "fetch", lambda link, timeout=15: dndbeyond.parse(fixture.read_text()))
    assert "isn't a D&D Beyond" in t["refresh_from_dndbeyond"](name="Agrippa")  # no link yet
    out = json.loads(t["refresh_from_dndbeyond"](name="Agrippa", link="https://www.dndbeyond.com/characters/123456"))
    assert out["level"] == 5 and out["carrying_differs"]["coin"]["gp"]["dndbeyond"] == 120
    got = json.loads(t["get_character"](name="Agrippa"))
    assert got["sheet_from"].startswith("D&D Beyond") and got["derived"]["ac"]["total"] == 19


def test_a_reference_titled_by_its_file_reads_like_a_title():
    from campaign.library import source_title

    assert source_title("Players_Guide_to_Odyssey_v1.pdf") == "Players Guide to Odyssey v1"
    assert source_title("Curse of Strahd.md") == "Curse of Strahd"


def test_only_the_dm_puts_fights_together(store):
    store.create_campaign("Ours", "dm")
    store.create_campaign("Theirs", "player")
    assert "encounter" in tools(store, "ours")
    assert "encounter" not in tools(store, "theirs")
