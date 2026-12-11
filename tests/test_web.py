import io
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from campaign import agent as agent_mod
from campaign.web import create_app

from test_agent import FakeClient, text, tool_use

EXAMPLE = Path(__file__).parent.parent / "examples" / "character.json"


@pytest.fixture
def client(tmp_path):
    # As a context manager, so the app's lifespan runs: that's where the digest loop lives.
    with TestClient(create_app(tmp_path / "web.db")) as c:
        yield c


def test_index_and_static(client):
    page = client.get("/")
    assert "app.js" in page.text and page.headers["cache-control"] == "no-cache"
    # Browsers check the scripts on every load, so a deploy reaches them at once; an unchanged one is a 304.
    script = client.get("/static/sheet.js")
    assert script.status_code == 200 and script.headers["cache-control"] == "no-cache"
    assert client.get("/static/sheet.js", headers={"If-None-Match": script.headers["etag"]}).status_code == 304


def test_character_lifecycle(client):
    # A character belongs to a campaign.
    assert client.post("/api/characters/import", files={"file": ("c.json", EXAMPLE.read_bytes())}).status_code == 422
    client.post("/api/campaigns", json={"name": "Strahd"})
    client.post("/api/campaigns", json={"name": "Avernus"})
    r = client.post("/api/characters/import", files={"file": ("c.json", EXAMPLE.read_bytes())},
                    data={"campaign": "strahd"})
    assert r.status_code == 201
    cid = r.json()["id"]
    assert r.json()["can_edit"] and r.json()["campaign"] == {"slug": "strahd", "name": "Strahd"}
    assert client.get("/api/characters").json()[0]["hp"]["current"] == 27
    assert [c["id"] for c in client.get("/api/campaigns/strahd/characters").json()] == [cid]
    assert client.get("/api/campaigns/avernus/characters").json() == []

    r = client.post(f"/api/characters/{cid}/hp", json={"delta": -30})
    assert r.json()["sheet"]["hp"]["current"] == 0

    sheet = r.json()["sheet"]
    sheet["resources"][0]["used"] = 3
    sheet["abilities"]["wis"] = 18
    r = client.put(f"/api/characters/{cid}", json={"sheet": sheet, "reason": "level up"})
    assert r.json()["derived"]["spell_save_dc"]["total"] == 14
    assert r.json()["log"][0]["reason"] == "level up"

    r = client.post(f"/api/characters/{cid}/rest", json={"long": True})
    assert r.json()["sheet"]["hp"]["current"] == 27
    assert r.json()["sheet"]["resources"][0]["used"] == 0

    sheet = r.json()["sheet"] | {"hp": {"base": 21, "current": "lots", "temp": 0}}
    assert client.put(f"/api/characters/{cid}", json={"sheet": sheet}).status_code == 422

    # The sheet is a player character in the campaign's world.
    eid = r.json()["entity_id"]
    entity = client.get(f"/api/campaigns/strahd/entities/{eid}").json()
    assert entity["kind"] == "pc" and entity["name"] == sheet["name"]
    assert entity["character"] == {"id": cid, "name": sheet["name"]}

    old_name = sheet["name"]
    sheet["hp"]["current"] = 5
    sheet["name"] = "Brannoc the Bold"  # renaming keeps the id, and the world follows
    assert client.put(f"/api/characters/{cid}", json={"sheet": sheet}).status_code == 200
    renamed = client.get(f"/api/characters/{cid}").json()
    assert renamed["sheet"]["name"] == "Brannoc the Bold" and renamed["entity_id"] == eid
    entity = client.get(f"/api/campaigns/strahd/entities/{eid}").json()
    assert entity["name"] == "Brannoc the Bold" and old_name in entity["aliases"]

    # Copying takes the character to another campaign as a separate sheet.
    copy = client.post(f"/api/characters/{cid}/copy", json={"campaign": "avernus"})
    assert copy.status_code == 201
    copy = copy.json()
    assert copy["id"] != cid and copy["campaign"]["slug"] == "avernus" and copy["entity_id"] != eid
    assert copy["copied_from"] == {"id": cid, "name": "Brannoc the Bold", "campaign": {"slug": "strahd", "name": "Strahd"}}
    assert client.post(f"/api/characters/{cid}/hp", json={"delta": -2}).json()["sheet"]["hp"]["current"] == 3
    assert client.get(f"/api/characters/{copy['id']}").json()["sheet"]["hp"]["current"] == 5  # independent
    assert client.post(f"/api/characters/{cid}/copy", json={"campaign": "strahd"}).status_code == 422
    assert client.post(f"/api/characters/{cid}/copy", json={"campaign": "avernus"}).status_code == 409

    # Names are unique within a campaign, not across them.
    assert client.post("/api/characters", json={"name": "Bob", "campaign": "strahd"}).status_code == 201
    assert client.post("/api/characters", json={"name": "Bob", "campaign": "strahd"}).status_code == 409
    other = client.post("/api/characters", json={"name": "Bob", "campaign": "avernus"})
    assert other.status_code == 201 and other.json()["campaign"] == {"slug": "avernus", "name": "Avernus"}
    assert client.delete(f"/api/characters/{cid}").status_code == 204
    assert client.get(f"/api/characters/{cid}").status_code == 404
    assert client.get(f"/api/characters/{copy['id']}").json()["copied_from"] is None  # the original is gone


def test_reference_upload_and_search(client):
    assert client.post("/api/campaigns", json={"name": "Strahd", "role": "player"}).status_code == 201
    again = client.post("/api/campaigns", json={"name": "Strahd"})
    assert again.status_code == 201 and again.json()["slug"] == "strahd-2"  # same name, new slug
    md = b"# Vallaki\n## Blue Water Inn\nUrwin Martikov runs the inn.\n"
    r = client.post(
        "/api/campaigns/strahd/sources",
        files={"file": ("notes.md", md)}, data={"kind": "notes", "dm_only": "false"},
    )
    assert r.json()["chunks"] == 1
    client.post("/api/campaigns/strahd/sources", files={"file": ("cos.md", b"# Secret\nUrwin is a wereraven.")}, data={"kind": "module"})
    sources = client.get("/api/campaigns/strahd/sources").json()
    assert [s["dm_only"] for s in sources] == [0, 1]
    # player campaign: the DM-only module is invisible to search
    hits = client.get("/api/campaigns/strahd/search", params={"q": "urwin"}).json()
    assert [h["source"] for h in hits] == ["notes"]
    assert client.post("/api/campaigns/strahd/sources", files={"file": ("x.docx", b"")}).status_code == 422
    assert client.delete(f"/api/campaigns/strahd/sources/{sources[1]['id']}").status_code == 204


def wait_for(client, job_id, slug="strahd"):
    for _ in range(100):
        job = client.get(f"/api/campaigns/{slug}/jobs/{job_id}").json()
        if job["state"] not in ("wanted", "running"):
            return job
        time.sleep(0.05)
    return job


def test_ingest_job_runs_in_background(client, monkeypatch):
    fake = FakeClient([
        ([tool_use("t1", "record_fact", entity="Ismark", kind="npc", statement="Ismark is alive",
                   attribute="status", value="alive")], "tool_use"),
        ([tool_use("t2", "add_journal_entry", text="Met Ismark at the tavern.", entities=["Ismark"])], "tool_use"),
        ([tool_use("t3", "finish_session", title="Blood on the Vine", summary="They met Ismark.")], "tool_use"),
        ([text("All recorded.")], "end_turn"),
    ])
    monkeypatch.setattr(agent_mod.budget, "client", lambda **_: fake)
    client.post("/api/campaigns", json={"name": "Strahd", "role": "dm"})
    assert client.post("/api/campaigns/strahd/ingest", data={"text": ""}).status_code == 422

    r = client.post(
        "/api/campaigns/strahd/ingest",
        files={"file": ("s1.txt", io.BytesIO(b"DM: A man in a cloak..."))},
        data={"played_on": "2026-10-25"},
    )
    assert r.json()["session"] == 1
    job = wait_for(client, r.json()["job"])
    assert job["state"] == "done" and job["kind"] == "ingest" and job["name"] == "s1.txt", job
    assert job["result"]["title"] == "Blood on the Vine" and job["result"]["review"] == "pending"
    assert [p["summary"] for p in job["result"]["proposals"]] == ["Recorded: Ismark is alive", "Journal: Met Ismark at the tavern."]
    assert any(e["kind"] == "tool" and "Recorded:" in e["text"] for e in job["log"])

    # Nothing has changed yet: the DM reviews it first.
    sessions = client.get("/api/campaigns/strahd/sessions").json()
    assert sessions["ingests"] == [] and [x["id"] for x in sessions["reviews"]] == [job["id"]]
    assert sessions["sessions"] == [] and sessions["next"] == 2  # the number stays taken while it waits
    assert client.get("/api/campaigns/strahd/entities").json()["entities"] == []

    # The DM keeps both, rewords the journal line and the title.
    made = client.post(f"/api/campaigns/strahd/ingests/{job['id']}/apply", json={
        "accepted": [0, 1], "edits": {"1": {"text": "Met Ismark at the Blood on the Vine."}},
        "title": "A man in a cloak"}).json()
    assert made["made"] == 2 and made["problems"] == [] and made["facts"] >= 1
    assert client.post(f"/api/campaigns/strahd/ingests/{job['id']}/apply", json={}).status_code == 409  # once
    sessions = client.get("/api/campaigns/strahd/sessions").json()
    assert sessions["reviews"] == [] and sessions["sessions"][0]["title"] == "A man in a cloak"
    assert sessions["sessions"][0]["played_on"] == "2026-10-25" and sessions["next"] == 2
    ismark = client.get("/api/campaigns/strahd/entities").json()["entities"][0]
    assert ismark["name"] == "Ismark" and ismark["current"] == {"status": "alive"}
    detail = client.get(f"/api/campaigns/strahd/entities/{ismark['id']}").json()
    assert detail["events"] == [{"session": 1, "text": "Met Ismark at the Blood on the Vine."}]

    assert client.get("/api/campaigns/strahd/journal").json()[0]["session"] == 1
    [upload] = sessions["sessions"][0]["uploads"]
    assert upload["name"] == "s1.txt" and upload["facts"] == 1 and upload["events"] == 1
    assert client.get(f"/api/campaigns/strahd/sources/{upload['source_id']}/original").content == b"DM: A man in a cloak..."
    r = client.post(f"/api/campaigns/strahd/uploads/{upload['id']}/revert").json()
    assert r["entities_removed"] == 1 and r["session_removed"]
    assert client.get("/api/campaigns/strahd/entities").json()["entities"] == []
    assert client.get("/api/campaigns/strahd/sessions").json()["sessions"] == []
    assert client.post(f"/api/campaigns/strahd/uploads/{upload['id']}/revert").status_code == 404


def test_more_about_a_session_adds_to_it_and_comes_back_out_alone(client, monkeypatch):
    clients = [
        FakeClient([
            ([tool_use("t1", "record_fact", entity="Ismark", kind="npc", statement="Ismark is alive",
                       attribute="status", value="alive")], "tool_use"),
            ([tool_use("t2", "add_journal_entry", text="Met Ismark at the tavern.", entities=["Ismark"])], "tool_use"),
            ([tool_use("t3", "finish_session", title="Night", summary="They met Ismark.")], "tool_use"),
            ([text("Done.")], "end_turn"),
        ]),
        FakeClient([
            ([tool_use("t1", "record_fact", entity="Ireena", kind="npc", statement="Ireena is Ismark's sister")], "tool_use"),
            ([tool_use("t2", "finish_session", title="Night",
                       summary="They met Ismark, and learned of his sister Ireena.")], "tool_use"),
            ([text("Added Ireena.")], "end_turn"),
        ]),
    ]
    used = []
    monkeypatch.setattr(agent_mod.budget, "client", lambda **_: used.append(clients.pop(0)) or used[-1])
    client.post("/api/campaigns", json={"name": "Strahd", "role": "dm"})
    first = wait_for(client, client.post("/api/campaigns/strahd/ingest", files={"file": ("night.txt", b"DM: ...")},
                                         data={"played_on": "2026-10-25"}).json()["job"])
    assert not first["result"]["adding"]
    client.post(f"/api/campaigns/strahd/ingests/{first['id']}/apply", json={"accepted": [0, 1]})

    # The DM's notes on the same evening, afterwards: they're about session 1, and add to it.
    r = client.post("/api/campaigns/strahd/ingest", data={"text": "Ireena is his sister.", "number": "1",
                                                          "played_on": "2026-11-01"})
    assert r.json()["session"] == 1
    second = wait_for(client, r.json()["job"])
    assert second["result"]["adding"] and second["name"] == "notes"
    system = used[1].requests[0]["system"][0]["text"]
    assert "Session 1 is already recorded, from night.txt" in system and "They met Ismark." in system
    client.post(f"/api/campaigns/strahd/ingests/{second['id']}/apply", json={"accepted": [0]})

    [session] = client.get("/api/campaigns/strahd/sessions").json()["sessions"]
    assert session["played_on"] == "2026-10-25"  # when it was played doesn't move
    assert session["summary"] == "They met Ismark, and learned of his sister Ireena."
    assert [(u["name"], u["facts"]) for u in session["uploads"]] == [("night.txt", 1), ("notes", 1)]
    names = lambda: sorted(e["name"] for e in client.get("/api/campaigns/strahd/entities").json()["entities"])
    assert names() == ["Ireena", "Ismark"]
    titles = [x["title"] for x in client.get("/api/campaigns/strahd/sources").json()]
    assert titles == ["Session 1: night.txt", "Session 1: notes"]

    # Taking the notes back leaves the transcript's record, and the recap as it was before them.
    r = client.post(f"/api/campaigns/strahd/uploads/{session['uploads'][1]['id']}/revert").json()
    assert r["facts"] == 1 and not r["session_removed"]
    [session] = client.get("/api/campaigns/strahd/sessions").json()["sessions"]
    assert session["summary"] == "They met Ismark." and [u["name"] for u in session["uploads"]] == ["night.txt"]
    assert names() == ["Ismark"]
    assert [x["title"] for x in client.get("/api/campaigns/strahd/sources").json()] == ["Session 1: night.txt"]
    assert client.post("/api/campaigns/strahd/ingest", data={"text": "x", "number": "0"}).status_code == 422


def test_a_dm_can_leave_out_what_the_notes_got_wrong_or_all_of_it(client, monkeypatch):
    def script():
        return FakeClient([
            ([tool_use("t1", "record_fact", entity="Ismark", kind="npc", statement="Ismark is alive",
                       attribute="status", value="alive")], "tool_use"),
            ([tool_use("t2", "record_fact", entity="Ireena", kind="npc", statement="Ireena is dead",
                       attribute="status", value="dead")], "tool_use"),  # misheard
            ([tool_use("t3", "finish_session", title="Night", summary="They met Ismark.")], "tool_use"),
            ([text("All recorded.")], "end_turn"),
        ])
    clients = [script(), script()]
    monkeypatch.setattr(agent_mod.budget, "client", lambda **_: clients.pop(0))
    client.post("/api/campaigns", json={"name": "Strahd", "role": "dm"})
    first = wait_for(client, client.post("/api/campaigns/strahd/ingest", data={"text": "notes"}).json()["job"])
    # Only Ismark: Ireena never died.
    assert client.post(f"/api/campaigns/strahd/ingests/{first['id']}/apply", json={"accepted": [0]}).json()["made"] == 1
    names = [e["name"] for e in client.get("/api/campaigns/strahd/entities").json()["entities"]]
    assert names == ["Ismark"]
    # The same notes again, as session 2, and none of it wanted.
    second = wait_for(client, client.post("/api/campaigns/strahd/ingest", data={"text": "notes"}).json()["job"])
    assert second["session"] == 2
    assert client.post(f"/api/campaigns/strahd/ingests/{second['id']}/discard").status_code == 204
    sessions = client.get("/api/campaigns/strahd/sessions").json()
    assert sessions["reviews"] == [] and [x["number"] for x in sessions["sessions"]] == [1] and sessions["next"] == 2
    assert [e["name"] for e in client.get("/api/campaigns/strahd/entities").json()["entities"]] == ["Ismark"]


def test_digest_endpoints_and_original_kept(client, monkeypatch):
    from campaign import digest
    from test_digest import BOOK, FakeDigest

    monkeypatch.setattr(digest, "MIN_LEAF_CHARS", 1)
    fake = FakeDigest()
    monkeypatch.setattr(digest.budget, "client", lambda **kw: fake)
    client.post("/api/campaigns", json={"name": "Strahd", "role": "dm"})
    book = BOOK.format(intro="", church="Donavich prays.").encode()
    r = client.post("/api/campaigns/strahd/sources", files={"file": ("book.md", book)},
                    data={"kind": "module", "digest_now": "true"}).json()
    assert r["pending"] == 8 and r["digesting"] is True
    assert r["estimate"]["calls"] == 8 and r["estimate"]["usd"] > 0
    for _ in range(100):
        src = client.get("/api/campaigns/strahd/sources").json()[0]
        if not src["digest"]["running"]:
            break
        time.sleep(0.05)
    assert src["digest"]["done"] == src["digest"]["total"] == 8
    assert src["digest"]["entities"] == 3 and src["has_original"]
    # The fake reports 100 input and 10 output tokens per call, at Opus prices.
    assert src["digest"]["spent_usd"] == pytest.approx(8 * (100 * 4 + 10 * 20) / 1e6)
    assert "estimate" not in src["digest"]  # nothing left to estimate

    outline = client.get(f"/api/campaigns/strahd/sources/{r['id']}/outline").json()
    assert outline[0]["parent_id"] is None and outline[0]["summary"].startswith("Branch summary")
    leaf = next(n for n in outline if n["kind"] == "leaf" and n["entity_count"])
    node = client.get(f"/api/campaigns/strahd/sources/{r['id']}/outline/{leaf['id']}").json()
    assert node["summary"] == leaf["summary"] and len(node["entities"]) == leaf["entity_count"]
    assert client.get(f"/api/campaigns/strahd/sources/{r['id'] + 1}/outline/{leaf['id']}").status_code == 404
    hits = client.get(f"/api/campaigns/strahd/sources/{r['id']}/entities", params={"q": "windmill hag"}).json()
    assert "Morgantha" in [e["name"] for e in hits]
    assert client.get(f"/api/campaigns/strahd/sources/{r['id']}/original").content == book

    # Re-uploading the same file is free, and nothing is left to digest.
    again = client.post("/api/campaigns/strahd/sources", files={"file": ("book.md", book)},
                        data={"title": "book", "digest_now": "true"}).json()
    # Asking for a digest is idempotent, and stopping just clears the target.
    assert client.post(f"/api/campaigns/strahd/sources/{r['id']}/digest").status_code == 202
    assert client.post(f"/api/campaigns/strahd/sources/{r['id']}/digest").status_code == 202
    assert client.get("/api/campaigns/strahd/sources").json()[0]["digest"]["target"] == digest.MODEL
    assert client.delete(f"/api/campaigns/strahd/sources/{r['id']}/digest").status_code == 204
    status = client.get("/api/campaigns/strahd/sources").json()[0]["digest"]
    assert status["target"] is None and not status["running"]
    assert again.pop("estimate")["calls"] == 0
    assert again == {"id": r["id"], "chunks": r["chunks"], "pending": 0, "digesting": False}
    assert client.post(f"/api/campaigns/strahd/sources/{r['id']}/digest").status_code == 202

    info = client.get("/api/info").json()
    assert info["schema_version"] >= 2 and info["originals"]["files"] == 1


def test_character_from_a_scan(client, monkeypatch):
    """The upload is checked at once; the reading is a job (test_jobs.py covers it in depth)."""
    from test_jobs import scan_client

    scan_client(monkeypatch)
    client.post("/api/campaigns", json={"name": "Strahd"})
    assert client.post("/api/campaigns/strahd/characters/from-scan",
                       files={"file": ("notes.txt", b"hi")}).status_code == 422
    r = client.post("/api/campaigns/strahd/characters/from-scan", files={"file": ("ireth.pdf", b"%PDF-1.7 fake")})
    assert r.status_code == 202
    job = wait_for(client, r.json()["job"])
    assert job["state"] == "done" and job["kind"] == "scan", job
    body = client.get(f"/api/characters/{job['result']['character']}").json()
    assert body["sheet"]["name"] == "Ireth" and body["derived"]["spell_save_dc"]["total"] == 8 + 3 + 2 and body["entity_id"]
    assert body["log"][0]["reason"] == f"read from ireth.pdf (job {job['id']})"
    assert [j["id"] for j in client.get("/api/campaigns/strahd/jobs?kind=scan").json()] == [job["id"]]

    # Reading the same sheet again: the name is taken, so it fails, and says why.
    again = wait_for(client, client.post("/api/campaigns/strahd/characters/from-scan",
                                         files={"file": ("ireth.png", b"png")}).json()["job"])
    assert again["state"] == "failed" and "already has a character called Ireth" in again["error"]
    assert client.post(f"/api/campaigns/strahd/jobs/{again['id']}/retry").status_code == 202
    # Failed again, it can be put away instead: dismissed, it's cancelled and leaves the list.
    again = wait_for(client, again["id"])
    assert again["state"] == "failed"
    assert client.delete(f"/api/campaigns/strahd/jobs/{again['id']}").status_code == 204
    assert client.get(f"/api/campaigns/strahd/jobs/{again['id']}").json()["state"] == "cancelled"

    # The scan is kept with the character it made, to check the sheet against.
    cid = job["result"]["character"]
    files = client.get(f"/api/characters/{cid}").json()["files"]
    assert [f["name"] for f in files] == ["ireth.pdf"]
    r = client.get(files[0]["url"])
    assert r.content == b"%PDF-1.7 fake" and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    # Another can be attached, and removed; a copy takes them along.
    assert client.post(f"/api/characters/{cid}/files", files={"file": ("notes.txt", b"x")}).status_code == 422
    after = client.post(f"/api/characters/{cid}/files", files={"file": ("back.jpg", b"jpg")}).json()["files"]
    assert [f["name"] for f in after] == ["ireth.pdf", "back.jpg"]
    assert client.delete(after[1]["url"]).status_code == 204
    client.post("/api/campaigns", json={"name": "Avernus"})
    copy = client.post(f"/api/characters/{cid}/copy", json={"campaign": "avernus"}).json()
    assert [f["name"] for f in copy["files"]] == ["ireth.pdf"]


def test_party_inventory(client):
    client.post("/api/campaigns", json={"name": "Strahd"})
    r = client.post("/api/characters/import", files={"file": ("c.json", EXAMPLE.read_bytes())}, data={"campaign": "strahd"})
    cid, me = r.json()["id"], r.json()["inventory"]["holder"]
    # What the file carried is the character's in the party's inventory, and their sheet counts the shield.
    assert r.json()["derived"]["ac"]["total"] == 18 and r.json()["inventory"]["purse"]["gp"] == 38
    assert [i["name"] for i in r.json()["inventory"]["items"]][:3] == ["Warhammer", "Chain mail", "Shield"]
    base = "/api/campaigns/strahd/inventory"
    inv = client.get(base).json()
    assert [(h["name"], h["kind"], h["can_edit"]) for h in inv["holders"]] == [
        ("The party", "party", True), ("Brannoc Ashvale", "character", True)]
    assert inv["can_define"] and inv["dm"]

    # Loot for the party; claiming some; giving it to an NPC by name.
    inv = client.post(f"{base}/items", json={"name": "Potion of healing", "qty": 3}).json()
    loot = inv["holders"][0]["items"][0]["id"]
    assert client.post(f"{base}/items", json={"name": " ", "qty": 1}).status_code == 422
    inv = client.post(f"{base}/items/{loot}/move", json={"to": me, "qty": 2}).json()
    mine = inv["holders"][1]["items"]
    assert next(i for i in mine if i["name"] == "Potion of healing")["qty"] == 4  # joined the two they had
    inv = client.post(f"{base}/items/{loot}/move", json={"to_name": "Vulkan"}).json()
    assert inv["holders"][-1]["name"] == "Vulkan" and inv["holders"][-1]["kind"] == "other"
    assert inv["log"][0]["text"] == "Vulkan took Potion of healing"
    assert client.post(f"{base}/items/999/move", json={"to": me}).status_code == 404

    # Selling: out of their things, the price into the party's purse, the buyer named.
    inv = client.post(f"{base}/items", json={"name": "Black pearl", "holder": me}).json()
    pearl = next(i for i in inv["holders"][1]["items"] if i["name"] == "Black pearl")["id"]
    assert client.post(f"{base}/items/{pearl}/sell", json={"price": {}}).status_code == 422
    inv = client.post(f"{base}/items/{pearl}/sell", json={"price": {"gp": 500}, "buyer": "Dimitra", "to_party": True}).json()
    assert "Black pearl" not in [i["name"] for i in inv["holders"][1]["items"]]
    assert inv["holders"][0]["purse"]["gp"] == 500
    assert inv["log"][0]["text"] == "Brannoc Ashvale sold Black pearl to Dimitra for 500 gp, into the party's purse"
    client.post(f"{base}/coin", json={"currency": {"gp": -500}})

    # Tapped, an item says what it is: the rules for it, and its world item.
    potion = next(i for i in mine if i["name"] == "Potion of healing")
    about = client.get(f"{base}/items/{potion['id']}/about").json()
    assert about["rules"][0]["name"] == "Potion of Healing" and "2d4 + 2" in about["rules"][0]["text"]
    assert about["license"].startswith("SRD 5.1")
    shield = next(i for i in mine if i["name"] == "Shield")
    about = client.get(f"{base}/items/{shield['id']}/about").json()
    assert about["world"]["name"] == "Shield" and about["rules"][0]["text"].startswith("**AC +2**")
    assert all(f.get("attribute") != "mechanics" for f in about["world"]["facts"])
    assert client.get(f"{base}/items/999/about").status_code == 404
    # Notes left blank are cleared, not kept as whitespace.
    inv = client.patch(f"{base}/items/{potion['id']}", json={"notes": "  "}).json()
    assert next(i for i in inv["holders"][1]["items"] if i["id"] == potion["id"])["notes"] == ""

    # Equipping and defining: the sheet follows the definition.
    shield = next(i for i in mine if i["name"] == "Shield")
    assert shield["item"]["name"] == "Shield" and shield["bonuses"][0]["amount"] == 2
    client.put(f"{base}/items/{shield['id']}/definition", json={"bonuses": [{"target": "ac", "amount": 3}]})
    assert client.get(f"/api/characters/{cid}").json()["derived"]["ac"]["total"] == 19
    client.patch(f"{base}/items/{shield['id']}", json={"equipped": False})
    assert client.get(f"/api/characters/{cid}").json()["derived"]["ac"]["total"] == 16

    # Coin: changes, never below zero; sharing the party's purse.
    assert client.post(f"{base}/coin", json={"currency": {"gp": 51}}).json()["holders"][0]["purse"]["gp"] == 51
    assert client.post(f"{base}/coin", json={"currency": {"gp": -60}}).status_code == 422
    inv = client.post(f"{base}/coin/split").json()
    assert inv["holders"][1]["purse"]["gp"] == 38 + 51 and inv["holders"][0]["purse"]["gp"] == 0
    inv = client.post(f"{base}/coin/give", json={"holder": me, "to": None, "currency": {"gp": 9}}).json()
    assert inv["holders"][0]["purse"]["gp"] == 9

    # Exported, the character carries their things; deleted, they go back to the party.
    exported = client.get(f"/api/characters/{cid}/export").json()
    assert exported["currency"]["gp"] == 80 and any(i["name"] == "Shield" and i["bonuses"] for i in exported["inventory"])
    assert client.delete(f"/api/characters/{cid}").status_code == 204
    inv = client.get(base).json()
    assert [h["name"] for h in inv["holders"]] == ["The party", "Vulkan"] and inv["holders"][0]["purse"]["gp"] == 89



DDB = Path(__file__).parent / "fixtures" / "dndbeyond_character.json"


def test_dndbeyond_link_parsing_and_reading():
    from campaign import dndbeyond

    assert dndbeyond.character_id("https://www.dndbeyond.com/characters/123456") == "123456"
    assert dndbeyond.character_id("https://www.dndbeyond.com/profile/someone/characters/123456/builder") == "123456"
    assert dndbeyond.character_id("123456") == "123456"
    with pytest.raises(dndbeyond.DndBeyondError, match="isn't a D&D Beyond"):
        dndbeyond.character_id("https://example.com/sheet")
    with pytest.raises(dndbeyond.DndBeyondError, match="from { to }"):
        dndbeyond.parse("<html>not json")
    file, leftover = dndbeyond.to_file(dndbeyond.parse(DDB.read_text()))
    d = file.derived()
    assert (file.name, file.species, file.alignment, file.level) == ("Agrippa", "Mountain Dwarf", "NG", 5)
    assert file.abilities["con"] == 16  # 14, +2 from being a mountain dwarf
    assert {p["label"]: p["value"] for p in d["ac"]["parts"]} == {"Chain Mail": 16, "Shield": 2, "Cloak of Protection": 1}
    assert d["hp_max"]["total"] == 44 + 3 * 5 + 2 * 5 and file.hp.current == 69 - 10  # Tough; 10 damage taken
    assert file.save_proficiencies == ["con", "str"] and "perception" in file.skill_proficiencies
    assert d["attacks"][0]["to_hit"]["total"] == 3 + 3 + 1 and d["attacks"][0]["text"] == "1d8+4 slashing"
    assert file.currency["gp"] == 120 and "Extra Attack" in file.features and "Indomitable" not in file.features
    assert {r.name: r.max for r in file.resources} == {"Hit Dice (d10)": 5}


def _ddb_spell(name, level, **extra):
    return {"prepared": False, "alwaysPrepared": False, "limitedUse": None, "componentId": 0, **extra, "definition": {
        "id": hash(name) % 10_000, "name": name, "level": level, "school": "Enchantment",
        "activation": {"activationTime": 1, "activationType": 4 if name == "Shield" else 1},
        "castingTimeDescription": "which you take when you are hit" if name == "Shield" else "",
        "range": {"origin": "Ranged", "rangeValue": 90, "aoeType": "Sphere", "aoeValue": 20},
        "duration": {"durationInterval": 1, "durationUnit": "Minute", "durationType": "Concentration"},
        "components": [1, 2, 3], "componentsDescription": "a pinch of sand",
        "concentration": True, "ritual": False,
        "description": "<p>Roll <strong>5d8</strong>.</p>\r\n<p><em>At Higher Levels.</em> More &amp; more:</p><ul><li>one</li></ul>"}}


def test_dndbeyond_spells_slots_and_uses():
    """A sorcerer knows their spells: D&D Beyond leaves them all unprepared, yet every one is ready to cast."""
    from campaign import dndbeyond

    data = dndbeyond.parse(DDB.read_text())
    sorcerer = {"id": 77, "level": 7, "hitDiceUsed": 4, "definition": {
        "name": "Sorcerer", "hitDice": 6, "spellCastingAbilityId": 6, "spellRules": {
            "levelSpellKnownMaxes": [0, 2, 3, 4, 5, 6, 7, 8], "levelPreparedSpellMaxes": [],
            "levelSpellSlots": [[0] * 9, [2], [3], [4, 2], [4, 3], [4, 3, 2], [4, 3, 3], [4, 3, 3, 1]]}},
        "classFeatures": []}
    data |= {
        "classes": [sorcerer],
        "classSpells": [{"characterClassId": 77, "spells": [_ddb_spell("Fire Bolt", 0), _ddb_spell("Sleep", 1),
                                                            _ddb_spell("Shield", 1)]}],
        "spells": {"race": [_ddb_spell("Enthrall", 2, componentId=555, limitedUse={
            "maxUses": 1, "numberUsed": 1, "resetType": 2})], "class": [], "item": [], "feat": []},
        "race": data["race"] | {"racialTraits": [{"definition": {"id": 555, "name": "Siren Song"}}]},
        "spellSlots": [{"level": 1, "used": 2, "available": 0}],
        "actions": {"class": [{"name": "Sorcery Points", "limitedUse": {"maxUses": 7, "numberUsed": 3, "resetType": 2}}]},
    }
    file, _ = dndbeyond.to_file(data)
    spells = {s.name: s for s in file.spells}
    assert all(s.prepared for s in file.spells)
    sleep = spells["Sleep"]
    assert (sleep.casting_time, sleep.range, sleep.components, sleep.duration, sleep.concentration) == (
        "1 action", "90 feet (20-foot sphere)", "V, S, M (a pinch of sand)", "1 minute", True)
    assert sleep.description == "Roll 5d8.\n\nAt Higher Levels. More & more:\n\n- one"
    assert spells["Shield"].casting_time == "1 reaction, which you take when you are hit"
    assert (spells["Enthrall"].source, spells["Enthrall"].spends) == ("Siren Song", "Enthrall")
    resources = {r.name: (r.max, r.used, r.recharge) for r in file.resources}
    assert resources == {
        "Spell slots (1st)": (4, 2, "long rest"), "Spell slots (2nd)": (3, 0, "long rest"),
        "Spell slots (3rd)": (3, 0, "long rest"), "Spell slots (4th)": (1, 0, "long rest"),
        "Hit Dice (d6)": (7, 4, "long rest"), "Enthrall": (1, 1, "long rest"), "Sorcery Points": (7, 3, "long rest")}

    # A cleric prepares: D&D Beyond's flags are what's ready (cantrips always are).
    cleric = {**sorcerer, "definition": {**sorcerer["definition"], "name": "Cleric", "spellRules": {
        **sorcerer["definition"]["spellRules"], "levelSpellKnownMaxes": [], "levelPreparedSpellMaxes": []}}}
    data["classes"] = [cleric]
    data["classSpells"][0]["spells"][2]["prepared"] = True
    file, _ = dndbeyond.to_file(data)
    assert {s.name: s.prepared for s in file.spells if not s.source} == {"Fire Bolt": True, "Sleep": False, "Shield": True}


def test_a_sheet_mirrored_from_dndbeyond(client, monkeypatch):
    from campaign import dndbeyond

    client.post("/api/campaigns", json={"name": "Odyssey"})
    r = client.post("/api/characters", json={"name": "Agrippa", "campaign": "odyssey", "in_app": False,
                                             "sheet_url": "https://www.dndbeyond.com/characters/123456"})
    cid = r.json()["id"]
    # Fetched if public; a private one says to make it public or paste its data.
    def private(link, timeout=15):
        raise dndbeyond.DndBeyondError("D&D Beyond won't share that character: it isn't public")
    monkeypatch.setattr(dndbeyond, "fetch", private)
    assert "isn't public" in client.post(f"/api/characters/{cid}/dndbeyond", json={}).json()["detail"]
    monkeypatch.setattr(dndbeyond, "fetch", lambda link, timeout=15: dndbeyond.parse(DDB.read_text()))
    r = client.post(f"/api/characters/{cid}/dndbeyond", json={}).json()
    assert r["sheet_source"] == "dndbeyond" and r["synced_at"] and r["sheet"]["classes"][0]["name"] == "Fighter"
    assert r["derived"]["ac"]["total"] == 19  # D&D Beyond's equipped gear counts, as it does there
    diff = r["dndbeyond"]["differences"]
    assert [m["name"] for m in diff["missing"]][:2] == ["Chain Mail", "Shield"] and diff["coin"]["gp"] == \
        {"dndbeyond": 120, "here": 0}
    assert r["dndbeyond"]["data_url"].endswith("/character/v5/character/123456")

    # Bringing some of it, and their coin, into the party's inventory.
    potions = next(m["index"] for m in diff["missing"] if m["name"] == "Potion of Healing")
    r = client.post(f"/api/characters/{cid}/dndbeyond/bring", json={"items": [potions, 3], "coin": True}).json()
    assert {i["name"]: i["qty"] for i in r["inventory"]["items"]} == {"Potion of Healing": 2, "Cloak of Protection": 1}
    assert r["inventory"]["purse"]["gp"] == 120 and r["dndbeyond"]["differences"]["coin"] == {}
    cloak = next(i for i in r["inventory"]["items"] if i["name"] == "Cloak of Protection")
    assert cloak["item"]["defined"] and cloak["requires_attunement"]  # a world item that does something now

    # Pasted data works the same; keeping it here stops the mirroring.
    r = client.post(f"/api/characters/{cid}/dndbeyond", json={"data": DDB.read_text()}).json()
    assert r["sheet_source"] == "dndbeyond"
    assert client.delete(f"/api/characters/{cid}/dndbeyond").json()["sheet_source"] == "app"


def test_a_new_character_from_dndbeyond(client, monkeypatch):
    """Importing from D&D Beyond makes the character there, mirrored, carrying what it says they carry."""
    from campaign import dndbeyond

    client.post("/api/campaigns", json={"name": "Odyssey"})
    assert client.post("/api/campaigns/odyssey/characters/from-dndbeyond", json={}).status_code == 422
    monkeypatch.setattr(dndbeyond, "fetch", lambda link, timeout=15: dndbeyond.parse(DDB.read_text()))
    r = client.post("/api/campaigns/odyssey/characters/from-dndbeyond",
                    json={"link": "https://www.dndbeyond.com/profile/x/characters/123456"})
    assert r.status_code == 201, r.text
    r = r.json()
    assert r["sheet_source"] == "dndbeyond" and r["sheet_url"] == "https://www.dndbeyond.com/characters/123456"
    assert r["sheet"]["classes"][0]["name"] == "Fighter" and r["inventory"]["purse"]["gp"] == 120
    assert r["dndbeyond"]["differences"]["missing"] == []  # what it carries came in with it
    # The same character again is a name already taken.
    assert client.post("/api/campaigns/odyssey/characters/from-dndbeyond", json={"data": DDB.read_text()}).status_code == 409


def test_reading_a_sheet_into_a_character_kept_elsewhere(client, monkeypatch):
    """A character added without a sheet can take one later: a character file, or a scan."""
    from test_jobs import scan_client

    client.post("/api/campaigns", json={"name": "Strahd"})
    new = lambda name: client.post("/api/characters", json={"name": name, "campaign": "strahd", "in_app": False}).json()
    brannoc = new("Brannoc")
    # A file: its sheet and name become theirs; they carried nothing yet, so its things come in too.
    r = client.post(f"/api/characters/{brannoc['id']}/import", files={"file": ("b.json", EXAMPLE.read_bytes())})
    assert r.status_code == 200, r.text
    r = r.json()
    assert r["name"] == "Brannoc Ashvale" and r["sheet_source"] == "app" and r["entity_id"] == brannoc["entity_id"]
    assert len(r["inventory"]["items"]) == 5 and r["inventory"]["purse"]["gp"] == 38
    assert client.post(f"/api/characters/{brannoc['id']}/import",
                       files={"file": ("b.json", EXAMPLE.read_bytes())}).status_code == 409  # has a sheet now

    # What the party already tracks for them stays, and the file's things don't come in on top.
    other = new("Other")
    holder = other["inventory"]["holder"]
    client.post("/api/campaigns/strahd/inventory/items", json={"name": "Lantern", "holder": holder})
    data = EXAMPLE.read_text().replace("Brannoc Ashvale", "Other")
    r = client.post(f"/api/characters/{other['id']}/import", files={"file": ("o.json", data.encode())}).json()
    assert r["sheet"] and [i["name"] for i in r["inventory"]["items"]] == ["Lantern"]

    # A scan, read in the background into the character it's for.
    scan_client(monkeypatch)
    ireth = new("Ireth")
    assert client.post("/api/campaigns/strahd/characters/from-scan", files={"file": ("i.pdf", b"%PDF-1.7")},
                       data={"character": brannoc["id"]}).status_code == 409  # has a sheet already
    r = client.post("/api/campaigns/strahd/characters/from-scan", files={"file": ("ireth.pdf", b"%PDF-1.7")},
                    data={"character": ireth["id"]})
    assert r.status_code == 202
    job = wait_for(client, r.json()["job"])
    assert job["state"] == "done" and job["character"] == ireth["id"] and job["result"]["character"] == ireth["id"], job
    body = client.get(f"/api/characters/{ireth['id']}").json()
    assert body["sheet"]["classes"][0]["name"] == "Wizard" and body["inventory"]["purse"]["gp"] == 12
    assert [f["name"] for f in body["files"]] == ["ireth.pdf"]
    assert len(client.get("/api/campaigns/strahd/characters").json()) == 3  # no new character


def test_dndbeyond_fetch_says_what_went_wrong(monkeypatch):
    import io
    import urllib.error

    from campaign import dndbeyond

    def answer(code):
        def urlopen(req, timeout):
            assert req.full_url == "https://character-service.dndbeyond.com/character/v5/character/123456"
            if code == 200:
                return io.BytesIO(DDB.read_bytes())
            raise urllib.error.HTTPError(req.full_url, code, "no", {}, None)
        return urlopen

    monkeypatch.setattr(dndbeyond.urllib.request, "urlopen", answer(200))
    assert dndbeyond.fetch("https://www.dndbeyond.com/characters/123456")["name"] == "Agrippa"
    for code, words in ((403, "isn't public"), (404, "no character"), (500, "answered 500")):
        monkeypatch.setattr(dndbeyond.urllib.request, "urlopen", answer(code))
        with pytest.raises(dndbeyond.DndBeyondError, match=words):
            dndbeyond.fetch("123456")


def test_the_world_reads_as_a_wiki(client):
    """Names link to pages, pages list where they're mentioned, and each session is a page of what it changed."""
    client.post("/api/campaigns", json={"name": "Strahd"})
    client.post("/api/characters/import", files={"file": ("c.json", EXAMPLE.read_bytes())}, data={"campaign": "strahd"})
    entity = client.get("/api/campaigns/strahd/entities").json()["entities"][0]
    links = client.get("/api/campaigns/strahd/links").json()
    assert links["links"][entity["name"]] == entity["id"] and str(entity["id"]) in links["entities"]
    assert client.get(f"/api/campaigns/strahd/entities/{entity['id']}").json()["mentioned_in"] == \
        {"entities": [], "sessions": [], "more": 0}
    assert client.get("/api/campaigns/strahd/sessions/1").status_code == 404


def test_healthz_says_which_commit_is_running(client, monkeypatch):
    from campaign import version

    version.commit.cache_clear()
    monkeypatch.setenv("CAMPAIGN_COMMIT", "a" * 40)  # what the image bakes in
    try:
        health = client.get("/healthz").json()
        assert health["ok"] and health["commit"] == "a" * 40 and health["started_at"]
        assert client.get("/api/info").json()["commit"] == "a" * 40
    finally:
        version.commit.cache_clear()
