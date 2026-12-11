"""Who can see and do what, once sign-in is on: invites, roles, access, characters, admin."""

import urllib.parse

from campaign.accounts import Accounts
from campaign.db import Store
from campaign.world import World

BOOK = [{"name": "Morgantha", "kind": "npc", "aliases": ["the windmill hag"], "summary": "A night hag.",
         "pages": [9], "facts": ["Sells dream pastries"], "stat_block": None}]


def invite_path(url):
    return urllib.parse.urlsplit(url).path


def setup_campaign(site):
    """A DM who owns a campaign with a DM-only module digested into the world."""
    dm = site.user("dm@example.com", admin=True)
    assert dm.post("/api/campaigns", json={"name": "Strahd", "role": "dm"}).json()["access"] == "owner"
    dm.post("/api/campaigns/strahd/sources", files={"file": ("cos.md", b"# Bonegrinder\nMorgantha is a night hag.")},
            data={"kind": "module"})
    s = Store(site.db)
    c = s.campaign("strahd")
    src = s.sources(c)[0]["id"]
    w = World(s, c)
    w.apply_book(src, BOOK, key="k")
    s.upsert_session(c, 1)
    w.record(w.resolve("Morgantha")["id"], "Morgantha bakes pies in the windmill", w.start_run("ingest", session=1), 1)
    s.close()
    return dm, src


def join(site, dm, who, role="player", access="viewer", **kw):
    r = dm.post("/api/campaigns/strahd/invites", json={"role": role, "access": access} | kw)
    assert r.status_code == 201, r.text
    path = invite_path(r.json()["url"])
    b = site.browser()
    first = b.get(path)
    assert first.status_code == 303 and first.headers["location"].startswith("/auth/login?invite=")
    token = urllib.parse.parse_qs(urllib.parse.urlsplit(first.headers["location"]).query)["invite"][0]
    landed = site.sign_in(b, who, invite=token)
    return b, landed, path


def test_invite_brings_a_new_person_into_one_campaign(site):
    dm, _ = setup_campaign(site)
    player, landed, path = join(site, dm, "pc@example.com")
    assert landed.status_code == 303 and landed.headers["location"] == "/#/campaigns/strahd"
    mine = player.get("/api/campaigns").json()
    assert [(c["slug"], c["role"], c["access"]) for c in mine] == [("strahd", "player", "viewer")]
    # The same person following their used link again just lands in the campaign.
    assert player.get(path).headers["location"] == "/#/campaigns/strahd"
    # Someone else can't reuse it.
    other = site.browser()
    assert other.get(path).status_code == 400 and "already been used" in other.get(path).text
    members = dm.get("/api/campaigns/strahd/members").json()["members"]
    assert [(m["email"], m["role"], m["access"]) for m in members] == [
        ("dm@example.com", "dm", "owner"), ("pc@example.com", "player", "viewer")]
    assert dm.get("/api/campaigns/strahd/invites").json() == []  # used up


def test_invites_can_be_tied_to_an_email_and_revoked(site):
    dm, _ = setup_campaign(site)
    r = dm.post("/api/campaigns/strahd/invites", json={"email": "pal@example.com"}).json()
    token = invite_path(r["url"]).rsplit("/", 1)[1]
    wrong = site.sign_in(site.browser(), "impostor@example.com", invite=token)
    assert wrong.status_code == 403 and "pal@example.com" in wrong.text
    _, ok, _ = join(site, dm, "pal@example.com", email="pal@example.com")
    assert ok.status_code == 303

    r = dm.post("/api/campaigns/strahd/invites", json={"max_uses": 5}).json()
    assert dm.delete(f"/api/campaigns/strahd/invites/{r['invite']['id']}").status_code == 204
    assert site.browser().get(invite_path(r["url"])).status_code == 400


def test_players_see_the_spoiler_filtered_world_and_cannot_change_it(site):
    dm, src = setup_campaign(site)
    player, _, _ = join(site, dm, "pc@example.com")
    dm_view = dm.get("/api/campaigns/strahd/entities").json()["entities"]
    assert [e["name"] for e in dm_view] == ["Morgantha"]
    ent = dm_view[0]["id"]
    detail = player.get(f"/api/campaigns/strahd/entities/{ent}").json()
    assert [f["statement"] for f in detail["facts"]] == ["Morgantha bakes pies in the windmill"]  # not "night hag"
    assert player.get("/api/campaigns/strahd/sources").json() == []  # DM-only module not even listed
    for path in (f"/api/campaigns/strahd/sources/{src}/outline", f"/api/campaigns/strahd/sources/{src}/original"):
        assert player.get(path).status_code == 404
    assert player.get("/api/campaigns/strahd/search", params={"q": "hag"}).json() == []
    # Viewers can't change anything.
    assert player.post(f"/api/campaigns/strahd/entities/{ent}/facts", json={"statement": "x"}).status_code == 403
    assert player.post("/api/campaigns/strahd/ingest", data={"text": "x"}).status_code == 403
    assert player.post("/api/campaigns/strahd/uploads/1/revert").status_code == 403
    assert player.post("/api/campaigns/strahd/invites", json={}).status_code == 403
    assert player.get("/api/campaigns/strahd/invites").status_code == 403


def test_player_editors_can_change_things_but_still_not_see_secrets(site):
    dm, src = setup_campaign(site)
    editor, _, _ = join(site, dm, "notes@example.com", access="editor")
    ent = dm.get("/api/campaigns/strahd/entities").json()["entities"][0]["id"]
    assert editor.post(f"/api/campaigns/strahd/entities/{ent}/facts", json={"statement": "Owes us 5 gp"}).status_code == 201
    assert [s["dm_only"] for s in editor.get("/api/campaigns/strahd/sources").json()] == [1]  # listed, to manage
    assert editor.get(f"/api/campaigns/strahd/sources/{src}/outline").status_code == 404  # but not readable
    assert editor.post("/api/campaigns/strahd/invites", json={}).status_code == 403  # owners only


def test_outsiders_cannot_tell_a_campaign_exists(site):
    setup_campaign(site)
    stranger = site.user("other@example.com")
    for path in ("/api/campaigns/strahd/entities", "/api/campaigns/strahd/sources", "/api/campaigns/strahd/members"):
        assert stranger.get(path).status_code == 404
    assert stranger.get("/api/campaigns").json() == []
    assert stranger.post("/api/characters", json={"name": "Spy", "campaign": "strahd"}).status_code == 404


def test_membership_management(site):
    dm, _ = setup_campaign(site)
    player, _, _ = join(site, dm, "pc@example.com")
    pid = player.get("/api/me").json()["id"]
    dm_id = dm.get("/api/me").json()["id"]
    assert dm.delete(f"/api/campaigns/strahd/members/{dm_id}").status_code == 409  # last owner
    assert player.delete(f"/api/campaigns/strahd/members/{dm_id}").status_code == 403
    r = dm.patch(f"/api/campaigns/strahd/members/{pid}", json={"role": "dm", "access": "editor"})
    assert ("pc@example.com", "dm", "editor") in [(m["email"], m["role"], m["access"]) for m in r.json()]
    assert player.delete(f"/api/campaigns/strahd/members/{pid}").status_code == 204  # leaving
    assert player.get("/api/campaigns/strahd/entities").status_code == 404


def test_character_sheets_belong_to_their_players(site):
    dm, _ = setup_campaign(site)
    alice, _, _ = join(site, dm, "alice@example.com")
    bob, _, _ = join(site, dm, "bob@example.com")
    sheet = alice.post("/api/characters", json={"name": "Ireth", "campaign": "strahd"}).json()
    cid = sheet["id"]
    assert sheet["can_edit"]
    # Party members can read it, but only its owner and the DM can change it.
    assert bob.get(f"/api/characters/{cid}").json()["can_edit"] is False
    assert bob.post(f"/api/characters/{cid}/hp", json={"delta": -3}).status_code == 403
    # Files kept with it: the party can look, only those who can change the sheet can attach.
    assert bob.post(f"/api/characters/{cid}/files", files={"file": ("x.pdf", b"%PDF")}).status_code == 403
    url = alice.post(f"/api/characters/{cid}/files", files={"file": ("x.pdf", b"%PDF")}).json()["files"][0]["url"]
    assert bob.get(url).status_code == 200 and bob.delete(url).status_code == 403
    assert dm.post(f"/api/characters/{cid}/hp", json={"delta": -3}).status_code == 200
    assert alice.post(f"/api/characters/{cid}/rest", json={"long": True}).status_code == 200
    # A player sees their own character in the world, even before anything has happened to it.
    assert alice.get(f"/api/campaigns/strahd/entities/{sheet['entity_id']}").json()["kind"] == "pc"
    # A sheet in a campaign you're not in is invisible.
    assert bob.post("/api/campaigns", json={"name": "Side Game", "role": "dm"}).status_code == 201
    side = bob.post("/api/characters", json={"name": "Side character", "campaign": "side-game"}).json()["id"]
    assert alice.get(f"/api/characters/{side}").status_code == 404
    assert {c["name"] for c in alice.get("/api/characters").json()} == {"Ireth"}
    assert {c["name"] for c in bob.get("/api/characters").json()} == {"Ireth", "Side character"}
    # Copying: only into a campaign you're in, and only a sheet you could edit.
    assert alice.post(f"/api/characters/{cid}/copy", json={"campaign": "side-game"}).status_code == 404
    assert bob.post(f"/api/characters/{cid}/copy", json={"campaign": "side-game"}).status_code == 403
    assert alice.post("/api/campaigns", json={"name": "One Shot", "role": "player"}).status_code == 201
    copy = alice.post(f"/api/characters/{cid}/copy", json={"campaign": "one-shot"}).json()
    assert copy["copied_from"]["id"] == cid and copy["can_edit"]
    assert bob.get(f"/api/characters/{copy['id']}").status_code == 404


def test_the_party_inventory_is_the_whole_partys(site):
    dm, _ = setup_campaign(site)
    alice, _, _ = join(site, dm, "alice@example.com")  # a player with viewer access
    bob, _, _ = join(site, dm, "bob@example.com")
    ireth = alice.post("/api/characters", json={"name": "Ireth", "campaign": "strahd"}).json()["inventory"]["holder"]
    base = "/api/campaigns/strahd/inventory"
    # Anyone in the party can add to the party's things and its purse, whatever their access.
    assert alice.post(f"{base}/coin", json={"currency": {"gp": 30}}).status_code == 200
    loot = alice.post(f"{base}/items", json={"name": "Silver mirror"}).json()["holders"][0]["items"][0]["id"]
    assert bob.get(base).json()["log"][0]["who"] == "alice@example.com"
    # Taking for a character, or changing what they have, needs the right to change that character.
    assert bob.post(f"{base}/items/{loot}/move", json={"to": ireth}).status_code == 403
    assert bob.post(f"{base}/coin/give", json={"to": ireth, "currency": {"gp": 10}}).status_code == 403
    assert alice.post(f"{base}/items/{loot}/move", json={"to": ireth}).status_code == 200
    assert bob.patch(f"{base}/items/{loot}", json={"equipped": True}).status_code == 403
    assert dm.patch(f"{base}/items/{loot}", json={"equipped": True}).status_code == 200
    assert [h["can_edit"] for h in bob.get(base).json()["holders"]] == [True, False]
    # Saying what an item does is the world's business: editors only. A secret stays the DM's.
    defn = {"bonuses": [{"target": "ac", "amount": 1}], "party_knows": False}
    assert alice.put(f"{base}/items/{loot}/definition", json=defn).status_code == 403
    assert dm.put(f"{base}/items/{loot}/definition", json=defn).status_code == 200
    seen = alice.get(base).json()["holders"][1]["items"][0]
    assert seen["name"] == "Silver mirror" and seen["bonuses"] == [] and seen["item"]["name"] is None
    assert dm.get(base).json()["holders"][1]["items"][0]["item"]["secret"]
    assert alice.get(f"{base}/items/{loot}/about").json()["world"] is None
    assert dm.get(f"{base}/items/{loot}/about").json()["world"]["name"] == "Silver mirror"
    # Outsiders can't see it.
    carol = site.user("carol@example.com")
    assert carol.get(base).status_code == 404


def test_admin_pages(site):
    dm, _ = setup_campaign(site)
    player, _, _ = join(site, dm, "pc@example.com")
    assert player.get("/api/admin/users").status_code == 403
    assert player.get("/api/info").status_code == 403
    users = dm.get("/api/admin/users").json()
    assert {u["email"] for u in users} == {"dm@example.com", "pc@example.com"}
    pid = next(u["id"] for u in users if u["email"] == "pc@example.com")
    dm_id = dm.get("/api/me").json()["id"]
    assert dm.patch(f"/api/admin/users/{dm_id}", json={"is_admin": False}).status_code == 409
    assert dm.delete(f"/api/admin/users/{pid}").status_code == 204
    assert player.get("/api/campaigns").status_code == 401  # signed out immediately

    r = dm.post("/api/admin/invites", json={"days": 3}).json()  # app access, no campaign
    newbie = site.browser()
    token = invite_path(r["url"]).rsplit("/", 1)[1]
    assert site.sign_in(newbie, "new@example.com", invite=token).headers["location"] == "/"
    assert newbie.get("/api/campaigns").json() == []
    assert newbie.post("/api/campaigns", json={"name": "My Game", "role": "dm"}).status_code == 201


def test_cli_bootstrap_claims_unowned_campaigns(site):
    s = Store(site.db)
    s.create_campaign("Made Locally", "player")
    acc = Accounts(s)
    me = acc.create_user("me@example.com", is_admin=True)
    assert acc.claim_unowned(me["id"]) == ["made-locally"]
    assert acc.claim_unowned(me["id"]) == []
    s.close()
    b = site.browser()
    site.sign_in(b, "me@example.com")
    assert [(c["slug"], c["role"], c["access"]) for c in b.get("/api/campaigns").json()] == [
        ("made-locally", "player", "owner")]


def test_a_dm_can_show_a_book_to_players_and_hide_it_again(site):
    dm, src = setup_campaign(site)
    player, _, _ = join(site, dm, "pc@example.com")
    editor, _, _ = join(site, dm, "notes@example.com", access="editor")
    ent = dm.get("/api/campaigns/strahd/entities").json()["entities"][0]["id"]
    facts = lambda who: [f["statement"] for f in who.get(f"/api/campaigns/strahd/entities/{ent}").json()["facts"]]  # noqa: E731
    assert "A night hag." not in facts(player)

    # A player-side editor can't reach a DM-only book, so can't reveal it either.
    assert editor.patch(f"/api/campaigns/strahd/sources/{src}", json={"dm_only": False}).status_code == 404
    assert player.patch(f"/api/campaigns/strahd/sources/{src}", json={"dm_only": False}).status_code == 403

    assert dm.patch(f"/api/campaigns/strahd/sources/{src}", json={"dm_only": False}).json() == {"id": src, "dm_only": False}
    assert [s["id"] for s in player.get("/api/campaigns/strahd/sources").json()] == [src]
    assert "A night hag." in facts(player)  # the book's facts come with it
    names = player.get("/api/campaigns/strahd/entities").json()["entities"][0]["aliases"]
    assert "the windmill hag" in names

    # Hidden again: the book's facts go, but what the party learned in play stays.
    dm.patch(f"/api/campaigns/strahd/sources/{src}", json={"dm_only": True})
    assert player.get("/api/campaigns/strahd/sources").json() == []
    assert facts(player) == ["Morgantha bakes pies in the windmill"]


def test_an_owner_can_change_their_own_role(site):
    dm, _ = setup_campaign(site)
    dm_id = dm.get("/api/me").json()["id"]
    r = dm.patch(f"/api/campaigns/strahd/members/{dm_id}", json={"role": "player"})
    assert r.status_code == 200
    assert dm.get("/api/campaigns").json()[0]["role"] == "player"
    src = dm.get("/api/campaigns/strahd/sources").json()[0]["id"]
    assert dm.get(f"/api/campaigns/strahd/sources/{src}/outline").status_code == 404  # now sees what players see
    # Still the owner: can hand the DM role back to themself, but not give up the last ownership.
    assert dm.patch(f"/api/campaigns/strahd/members/{dm_id}", json={"role": "dm"}).status_code == 200
    assert dm.patch(f"/api/campaigns/strahd/members/{dm_id}", json={"access": "editor"}).status_code == 409


def test_characters_whose_sheets_are_kept_elsewhere(site):
    """A party member can keep their sheet on D&D Beyond or paper: the app tracks what they carry."""
    dm, _ = setup_campaign(site)
    alice, _, _ = join(site, dm, "alice@example.com")
    bob, _, _ = join(site, dm, "bob@example.com")
    url = "https://www.dndbeyond.com/characters/123"
    r = alice.post("/api/characters", json={"name": "Agrippa", "campaign": "strahd", "in_app": False, "sheet_url": url})
    assert r.status_code == 201 and r.json()["sheet"] is None and r.json()["derived"] is None
    agrippa, holder = r.json()["id"], r.json()["inventory"]["holder"]
    card = next(c for c in alice.get("/api/campaigns/strahd/characters").json() if c["id"] == agrippa)
    assert card == card | {"in_app": False, "sheet_url": url, "hp": None}
    # Claiming for them works like for anyone; Alice plays Agrippa, so Bob can't.
    base = "/api/campaigns/strahd/inventory"
    loot = dm.post(f"{base}/items", json={"name": "Shield of Volkan"}).json()["holders"][0]["items"][0]["id"]
    assert bob.post(f"{base}/items/{loot}/move", json={"to": holder}).status_code == 403
    assert alice.post(f"{base}/items/{loot}/move", json={"to": holder}).status_code == 200
    assert alice.post(f"/api/characters/{agrippa}/hp", json={"delta": -3}).status_code == 409
    # A character nobody here plays is the table's: anyone in the campaign looks after what they carry.
    s = Store(site.db)
    camp = s.campaign("strahd")
    s.create_character(None, camp.id, name="Lyra", reason="added")
    s.close()
    lyra_holder = next(h["id"] for h in bob.get(base).json()["holders"] if h["name"] == "Lyra")
    assert bob.post(f"{base}/items/{loot}/move", json={"to": lyra_holder}).status_code == 403  # not Bob's to give
    potion = bob.post(f"{base}/items", json={"name": "Potion"}).json()["holders"][0]["items"][0]["id"]
    assert bob.post(f"{base}/items/{potion}/move", json={"to": lyra_holder}).status_code == 200
    # Renaming, moving the sheet, and starting one here later; what they carry stays.
    assert alice.patch(f"/api/characters/{agrippa}", json={"name": "Agrippa the Bold"}).json()["name"] == "Agrippa the Bold"
    assert alice.patch(f"/api/characters/{agrippa}", json={"sheet_url": ""}).json()["sheet_url"] is None
    started = alice.post(f"/api/characters/{agrippa}/sheet").json()
    assert started["sheet"]["name"] == "Agrippa the Bold" and started["inventory"]["items"][0]["name"] == "Shield of Volkan"
    assert alice.post(f"/api/characters/{agrippa}/sheet").status_code == 409


def test_the_campaigns_owners_decide_who_plays_each_character(site):
    """A character made by the DM can be given to a member, or to whoever takes an invite made for it."""
    dm, _ = setup_campaign(site)
    alice, _, _ = join(site, dm, "alice@example.com")
    members = {m["email"]: m["user_id"] for m in dm.get("/api/campaigns/strahd/members").json()["members"]}
    ireth = dm.post("/api/characters", json={"name": "Ireth", "campaign": "strahd"}).json()
    assert ireth["player"]["email"] == "dm@example.com" and ireth["can_assign"]
    cid = ireth["id"]
    # Owners only, and only to someone in the campaign.
    assert alice.get(f"/api/characters/{cid}").json()["can_assign"] is False
    assert alice.put(f"/api/characters/{cid}/player", json={"user_id": members["alice@example.com"]}).status_code == 403
    assert alice.post(f"/api/characters/{cid}/invite", json={}).status_code == 403
    outsider = site.user("out@example.com")
    assert outsider.get(f"/api/characters/{cid}").status_code == 404
    s = Store(site.db)
    out_id = Accounts(s).user_by_email("out@example.com")["id"]
    s.close()
    assert dm.put(f"/api/characters/{cid}/player", json={"user_id": out_id}).status_code == 422
    # Given to Alice: hers to change now, and the card says who plays it.
    r = dm.put(f"/api/characters/{cid}/player", json={"user_id": members["alice@example.com"]}).json()
    assert r["player"]["email"] == "alice@example.com"
    assert alice.get(f"/api/characters/{cid}").json()["can_edit"]
    card = next(c for c in alice.get("/api/campaigns/strahd/characters").json() if c["id"] == cid)
    assert card["player"]["email"] == "alice@example.com" and card["mine"]
    # Nobody's: the table looks after it.
    assert dm.put(f"/api/characters/{cid}/player", json={"user_id": None}).json()["owned"] is False

    # An invite for the character: whoever takes it joins as a player and plays it.
    r = dm.post(f"/api/characters/{cid}/invite", json={"email": "bob@example.com"})
    assert r.status_code == 201, r.text
    assert r.json()["invite"]["character_name"] == "Ireth" and r.json()["invite"]["max_uses"] == 1
    pending = dm.get("/api/campaigns/strahd/invites").json()
    assert [(i["email"], i["character_name"]) for i in pending] == [("bob@example.com", "Ireth")]
    bob = site.browser()
    token = invite_path(r.json()["url"]).rsplit("/", 1)[1]
    assert site.sign_in(bob, "bob@example.com", invite=token).headers["location"] == "/#/campaigns/strahd"
    assert [(c["slug"], c["role"]) for c in bob.get("/api/campaigns").json()] == [("strahd", "player")]
    mine = bob.get(f"/api/characters/{cid}").json()
    assert mine["can_edit"] and mine["player"]["email"] == "bob@example.com"

    # A member given a link for a character takes it too.
    r = dm.post(f"/api/characters/{cid}/invite", json={}).json()
    assert alice.get(invite_path(r["url"])).headers["location"] == "/#/campaigns/strahd"
    assert dm.get(f"/api/characters/{cid}").json()["player"]["email"] == "alice@example.com"
    assert alice.get(invite_path(r["url"])).status_code == 303  # used, but she's in: no harm
