"""The world model: entities, facts over time, events, and the runs that wrote them.

**Identity.** An entity is one person, place or thing in the campaign, with
a canonical name and aliases. Book material, session transcripts and chat
all attach to the same entity, so "Morgantha", "the hag" and "the baker"
share one record.

**Facts over time.** A fact is true from one session to another, according
to a source. Session numbers are the clock; session 0 is the world before
play, which is where the book's facts start. A fact with an `attribute`
fills a single-valued slot (status, location, holder...): recording a new
value ends the old one at that session, and the old one stays as history.
A fact without an attribute is a statement that holds until it's ended.
Nothing is overwritten, so the past is always queryable: "as of session 4,
where was Ireena?"

**Sources and knowledge.** Each fact records where it came from (a book
page, a session, chat) and since when the party has known it, so spoiler
filtering is per fact: the party can know Morgantha runs a bakery long
before they learn she's a hag.

**Runs.** Every write belongs to a run: applying a book's digest, ingesting
a session, a chat, a manual edit. Deleting a run undoes exactly what it
did, including reopening facts it ended (see the schema's triggers).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from typing import Any

from .db import Campaign, Store, now

# Common single-valued attributes. Any attribute works; these are suggested.
ATTRIBUTES = ("status", "location", "holder", "disposition", "leader", "allegiance", "condition")
SUMMARY_VERSION = 1
# How a book's catalog is matched onto the world. Bump it when that changes,
# and every digested book is applied again (from the cache: no API calls).
APPLY_VERSION = 5

# Aliases that describe rather than name ("the Titan", "her father") or are a
# map's keys ("M1"): kept for finding things, never used to decide that two
# entries are one thing, since many different things answer to them.
_DESCRIPTIVE = re.compile(r"^(the|a|an|his|her|their|its|our|my|this|that|these|those)\s", re.IGNORECASE)
_MAP_KEY = re.compile(r"^[a-z]{0,3}\d+[a-z]?$", re.IGNORECASE)


TREASURE = "Treasure: "  # starts the statement of each thing of value the book puts somewhere
# Attributes too long to list among an entity's current values. "mechanics" is an item's
# definition, what it does for whoever has it equipped (charsheet.ItemMechanics, as JSON).
BULKY = ("stat_block", "read_aloud", "mechanics")
USES_STAT_BLOCK = "uses_stat_block"  # the name of the creature whose stat block an entity runs on


def _singulars(name: str) -> list[str]:
    """A stat block's name as given, then as singular as English plurals allow ("scouts", "wolves")."""
    out = [name]
    for plural, single in (("ves", "f"), ("ies", "y"), ("es", ""), ("s", "")):
        if name.lower().endswith(plural) and len(name) > len(plural) + 1:
            out.append(name[: -len(plural)] + single)
    return list(dict.fromkeys(out))


def _naming(alias: str) -> bool:
    """Whether an alias names one thing, rather than describing it."""
    a = alias.strip()
    return len(a) > 2 and not _DESCRIPTIVE.match(a) and not _MAP_KEY.match(a)


# The order a name's owners are chosen in when several things share it: people before places
# before things before what the book merely mentions.
_LINK_ORDER = ("pc", "npc", "location", "faction", "quest", "item", "monster", "lore")


def _link_handle(name: str) -> str | None:
    """The words in running text that a name links from, or None if it doesn't name one thing.

    "the Silver City" links from "Silver City", so it links however the sentence
    begins; "the leader of the cult" or "she who knows" describe, and "C3" is a
    map key, so they don't. Matching is by case: a name is written capitalized.
    """
    a = " ".join(name.split())
    if _MAP_KEY.match(a):
        return None
    if (m := re.match(r"^the\s+(.+)$", a, re.IGNORECASE)) and m.group(1)[:1].isupper():
        a = m.group(1)
    return a if len(a) >= 3 and a[:1].isupper() else None


def _name_keys(name: str) -> set[str]:
    """What a name is called with its punctuation and any epithet after a comma dropped:
    "Sydon, Lord of Storms" and "Sydon, The Lord of Storms" are both "sydon",
    "Versi, the Oracle" is also "versi the oracle"."""
    def norm(s: str) -> str:
        return " ".join(re.sub(r"[^\w\s]", " ", s.lower()).split())

    keys = {norm(name)}
    if "," in name and _naming(base := name.split(",", 1)[0]):
        keys.add(norm(base))
    return {k for k in keys if k}


def _family(kind: str) -> str:
    """Kinds that can be one thing: a named creature may be filed as an npc or a monster."""
    return "creature" if kind in ("npc", "monster") else kind
SUMMARY_MODEL = os.environ.get("CAMPAIGN_MODEL", "claude-opus-5-5")

FACT_COLUMNS = (
    "f.id, f.entity_id, f.attribute, f.value, f.statement, f.modality, f.valid_from, f.valid_to,"
    " f.party_knows_from, f.pages, f.source_id, s.title AS source, r.kind AS origin, r.session AS run_session"
)


class World:
    def __init__(self, store: Store, campaign: Campaign):
        self.store = store
        self.campaign = campaign
        self.conn = store.conn

    @property
    def _alias_filter(self) -> str:
        """SQL condition on an aliases row: in a player's view, only names the party knows.

        "The windmill hag" would give away who the kindly baker is, and a
        disguise's true name who the stranger is, as surely as a fact would.
        """
        if not self.campaign.spoiler_safe:
            return ""
        return f" AND party_knows_from IS NOT NULL AND party_knows_from <= {int(self.now)}"

    @property
    def now(self) -> int:
        return self.store.current_session(self.campaign)

    # -- runs -----------------------------------------------------------------

    def start_run(self, kind: str, session: int | None = None, source_id: int | None = None, label: str = "") -> int:
        with self.conn:
            return self.conn.execute(
                "INSERT INTO runs (campaign_id, kind, session, source_id, label, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (self.campaign.id, kind, session, source_id, label, now()),
            ).lastrowid

    def revert_run(self, run_id: int) -> dict[str, int]:
        counts = {
            "facts": self.conn.execute("SELECT count(*) FROM facts WHERE run_id = ?", (run_id,)).fetchone()[0],
            "reopened": self.conn.execute("SELECT count(*) FROM facts WHERE closed_by_run = ?", (run_id,)).fetchone()[0],
            "events": self.conn.execute("SELECT count(*) FROM events WHERE run_id = ?", (run_id,)).fetchone()[0],
        }
        with self.conn:
            self.conn.execute("DELETE FROM runs WHERE id = ? AND campaign_id = ?", (run_id, self.campaign.id))
        counts["entities_removed"] = self._remove_orphans()
        return counts

    def revert_upload(self, run_id: int) -> dict[str, Any]:
        """Take back one upload about a session (an ingest run): what it recorded, and its text.

        The session's other uploads stay. If it was the session's latest, the title and recap go
        back to what they were before it; a session nothing is left in goes away, and its number
        with it."""
        run = self.conn.execute(
            "SELECT id, session, source_id, recap_before FROM runs WHERE id = ? AND campaign_id = ? AND kind = 'ingest'",
            (run_id, self.campaign.id),
        ).fetchone()
        if run is None:
            raise KeyError(f"no upload {run_id}")
        number = run["session"]
        latest = self.conn.execute(
            "SELECT max(id) FROM runs WHERE campaign_id = ? AND kind = 'ingest' AND session = ?",
            (self.campaign.id, number),
        ).fetchone()[0] == run_id
        counts: dict[str, Any] = self.revert_run(run_id)
        with self.conn:
            if run["source_id"] is not None:
                self.conn.execute("DELETE FROM sources WHERE id = ? AND campaign_id = ?", (run["source_id"], self.campaign.id))
            if latest and run["recap_before"]:
                before = json.loads(run["recap_before"])
                self.conn.execute(
                    "UPDATE sessions SET title = ?, summary = ? WHERE campaign_id = ? AND number = ?",
                    (before["title"], before["summary"], self.campaign.id, number),
                )
            # Nothing else written at that session (no uploads, no chat): there was no such session.
            gone = self.conn.execute(
                "DELETE FROM sessions WHERE campaign_id = ? AND number = ? AND kind = 'played'"
                " AND NOT EXISTS (SELECT 1 FROM runs WHERE campaign_id = ? AND session = ?)",
                (self.campaign.id, number, self.campaign.id, number),
            ).rowcount
        counts["session"] = number
        counts["session_removed"] = bool(gone)
        return counts

    def _remove_orphans(self) -> int:
        with self.conn:
            return self.conn.execute(
                "DELETE FROM entities WHERE campaign_id = ?"
                " AND id NOT IN (SELECT entity_id FROM characters WHERE entity_id IS NOT NULL)"
                " AND id NOT IN (SELECT holder_id FROM holdings WHERE holder_id IS NOT NULL)"
                " AND id NOT IN (SELECT item_id FROM holdings WHERE item_id IS NOT NULL)"
                " AND id NOT IN (SELECT holder_id FROM purses WHERE holder_id IS NOT NULL)"
                " AND id NOT IN (SELECT entity_id FROM facts)"
                " AND id NOT IN (SELECT entity_id FROM aliases)"
                " AND id NOT IN (SELECT entity_id FROM event_entities)",
                (self.campaign.id,),
            ).rowcount

    # -- identity -------------------------------------------------------------

    def entity(self, entity_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT id, kind, name FROM entities WHERE id = ? AND campaign_id = ?", (entity_id, self.campaign.id)
        ).fetchone()
        if row is None:
            return None
        e = dict(row)
        names = self.conn.execute(
            f"SELECT alias, party_knows_from FROM aliases WHERE entity_id = ?{self._alias_filter} ORDER BY id",
            (entity_id,)).fetchall()
        e["aliases"] = [r["alias"] for r in names]
        if secret := [r["alias"] for r in names if r["party_knows_from"] is None]:
            e["secret_aliases"] = secret  # the DM's view: names the players don't see
        return e

    def resolve(self, name: str, kind: str | None = None, every_alias: bool = False) -> dict[str, Any] | None:
        """The entity called `name`, by canonical name or alias; same kind preferred.

        In a player's view, aliases from DM-only material don't count, unless
        `every_alias` (for matching the book's own entries when applying it).
        """
        rows = self._named(name, every_alias)
        if not rows:
            return None
        best = next((r for r in rows if r["kind"] == kind), rows[0])
        return self.entity(best["id"])

    def _named(self, name: str, every_alias: bool = False) -> list[sqlite3.Row]:
        """Every entity called `name`, by canonical name or alias: its own name before someone's alias."""
        alias_filter = "" if every_alias else self._alias_filter
        return self.conn.execute(
            "SELECT e.id, e.kind FROM entities e WHERE e.campaign_id = ? AND (e.name = ? COLLATE NOCASE"
            f" OR e.id IN (SELECT entity_id FROM aliases WHERE alias = ?{alias_filter}))"
            " ORDER BY e.name = ? COLLATE NOCASE DESC, e.id",
            (self.campaign.id, name.strip(), name.strip(), name.strip()),
        ).fetchall()

    def creature(self, name: str, exclude: set[int] = frozenset()) -> dict[str, Any] | None:
        """The entity to run when a fight names `name`: of everything called that, one with a stat
        block (its own or one it uses) first, then a creature rather than lore or a place ("Sydon" is
        both a piece of lore and the Titan, Sydon, Lord of Storms, whose block it is)."""
        rows = [r for r in self._named(name) if r["id"] not in exclude]
        creatures = [r for r in rows if _family(r["kind"]) == "creature" or r["kind"] == "pc"]
        armed = next((r for r in creatures if self.stat_block(r["id"])), None)
        best = armed or (creatures[0] if creatures else rows[0] if rows else None)
        return self.entity(best["id"]) if best else None

    def ensure_entity(self, name: str, kind: str) -> dict[str, Any]:
        found = self.resolve(name, kind)
        if found:
            return found
        with self.conn:
            entity_id = self.conn.execute(
                "INSERT INTO entities (campaign_id, kind, name, created_at) VALUES (?, ?, ?, ?)",
                (self.campaign.id, kind, name.strip(), now()),
            ).lastrowid
        return self.entity(entity_id)

    def character_entity(self, name: str, character_id: int) -> int:
        """The player-character entity a sheet called `name` is.

        One already in this world by that name or alias (say, from a session
        ingest before the sheet existed), unless another sheet has it;
        otherwise a new one.
        """
        found = self.resolve(name, "pc", every_alias=True)
        if found and found["kind"] == "pc" and not self.conn.execute(
            "SELECT 1 FROM characters WHERE entity_id = ? AND id != ?", (found["id"], character_id)
        ).fetchone():
            return found["id"]
        with self.conn:
            return self.conn.execute(
                "INSERT INTO entities (campaign_id, kind, name, created_at) VALUES (?, 'pc', ?, ?)",
                (self.campaign.id, name.strip(), now()),
            ).lastrowid

    def rename_character(self, entity_id: int, name: str) -> None:
        """Follow a sheet's rename: the entity takes the new name and keeps the old one as an alias."""
        e = self.entity(entity_id)
        if e is None or e["name"] == name.strip():
            return
        run = self.start_run("manual", label=f"renamed {e['name']} to {name.strip()}")
        try:
            with self.conn:
                self.conn.execute("UPDATE entities SET name = ? WHERE id = ?", (name.strip(), entity_id))
        except sqlite3.IntegrityError:  # another pc already has that name: answer to it as an alias instead
            self.add_alias(entity_id, name, run)
            return
        self.add_alias(entity_id, e["name"], run)

    def add_alias(self, entity_id: int, alias: str, run_id: int, known_from: int | None = 0) -> None:
        """Another name the entity answers to, known to the party from session `known_from` (None: a
        name they don't know). A name it already has keeps the earlier of the two times it was known."""
        alias = alias.strip()
        e = self.entity(entity_id)
        if not alias or not e or alias.lower() == e["name"].lower():
            return
        with self.conn:
            self._upsert_alias(entity_id, alias, run_id, known_from)

    def _upsert_alias(self, entity_id: int, alias: str, run_id: int, known_from: int | None) -> None:
        """add_alias's write, in the caller's transaction."""
        self.conn.execute(
            "INSERT INTO aliases (entity_id, alias, run_id, party_knows_from) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (entity_id, alias) DO UPDATE SET party_knows_from = CASE"
            "  WHEN aliases.party_knows_from IS NULL THEN excluded.party_knows_from"
            "  WHEN excluded.party_knows_from IS NULL THEN aliases.party_knows_from"
            "  ELSE min(aliases.party_knows_from, excluded.party_knows_from) END",
            (entity_id, alias, run_id, known_from),
        )

    def alias_known(self, entity_id: int, alias: str, known_from: int | None) -> bool:
        """Say whether, and since when, the party knows the entity by this name. False if it has no such alias."""
        with self.conn:
            return self.conn.execute(
                "UPDATE aliases SET party_knows_from = ? WHERE entity_id = ? AND alias = ?",
                (known_from, entity_id, alias.strip()),
            ).rowcount > 0

    def remove_alias(self, entity_id: int, alias: str) -> bool:
        """The entity no longer answers to this name. False if it had no such alias."""
        with self.conn:
            gone = self.conn.execute(
                "DELETE FROM aliases WHERE entity_id = ? AND alias = ?", (entity_id, alias.strip())).rowcount > 0
        if gone:
            self._remove_orphans()
        return gone

    def rename(self, entity_id: int, name: str) -> dict[str, Any]:
        """Give an entity a different name. One of its aliases that is the new name stops being one;
        the old name isn't kept (add it as an alias for that). ValueError if another has the name."""
        e = self.entity(entity_id)
        name = name.strip()
        if e is None or not name:
            raise ValueError("no such entity, or no name")
        try:
            with self.conn:
                self.conn.execute("UPDATE entities SET name = ? WHERE id = ?", (name, entity_id))
                self.conn.execute("DELETE FROM aliases WHERE entity_id = ? AND alias = ?", (entity_id, name))
        except sqlite3.IntegrityError:
            raise ValueError(f"another {e['kind']} is already called {name!r}") from None
        return self.entity(entity_id)

    def deletable(self, entity_id: int) -> str | None:
        """Why an entity can't be deleted outright, or None if it can: it's from the reference material,
        or is a character or holds or is something in the party's inventory."""
        checks = (
            ("the reference material describes it", "SELECT 1 FROM facts f JOIN runs r ON r.id = f.run_id"
             " WHERE f.entity_id = :id AND r.kind = 'book' UNION SELECT 1 FROM aliases a JOIN runs r ON r.id = a.run_id"
             " WHERE a.entity_id = :id AND r.kind = 'book'"),
            ("it's a character in the party", "SELECT 1 FROM characters WHERE entity_id = :id"),
            ("it's in the party's inventory", "SELECT 1 FROM holdings WHERE :id IN (holder_id, item_id)"
             " UNION SELECT 1 FROM purses WHERE holder_id = :id"),
        )
        for why, sql in checks:
            if self.conn.execute(sql, {"id": entity_id}).fetchone():
                return why
        return None

    def delete_entity(self, entity_id: int) -> bool:
        """Delete an entity that shouldn't exist, and everything recorded about it (see deletable).
        Journal entries stay, without it among who was involved."""
        if self.entity(entity_id) is None or self.deletable(entity_id):
            return False
        with self.conn:
            self.conn.execute("DELETE FROM entities WHERE id = ? AND campaign_id = ?", (entity_id, self.campaign.id))
        return True

    def _merge_pair(self, keep_id: int, other_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """Both entities of a merge. KeyError if either isn't there or they're the same; ValueError
        if they can't be one thing (each is a party character with a sheet)."""
        keep, other = self.entity(keep_id), self.entity(other_id)
        if not keep or not other or keep_id == other_id:
            raise KeyError("both entities must exist and differ")
        sheets = self.conn.execute("SELECT count(DISTINCT entity_id) FROM characters WHERE entity_id IN (?, ?)",
                                   (keep_id, other_id)).fetchone()[0]
        if sheets == 2:
            raise ValueError(f"{keep['name']} and {other['name']} each have a character sheet")
        return keep, other

    def _name_known_from(self, entity_id: int) -> int | None:
        """Since when the party has known of an entity, so knows its name: the first fact or name of
        it they learned, the first journal entry it's in, or always for what's in their inventory or
        a character of theirs. None if they've never heard of it."""
        return self.conn.execute(
            "SELECT min(s) FROM (SELECT party_knows_from AS s FROM facts WHERE entity_id = :id"
            " UNION ALL SELECT party_knows_from FROM aliases WHERE entity_id = :id"
            " UNION ALL SELECT e.session FROM events e JOIN event_entities x ON x.event_id = e.id WHERE x.entity_id = :id"
            " UNION ALL SELECT 0 FROM characters WHERE entity_id = :id"
            " UNION ALL SELECT 0 FROM holdings WHERE :id IN (holder_id, item_id)"
            " UNION ALL SELECT 0 FROM purses WHERE holder_id = :id)", {"id": entity_id},
        ).fetchone()[0]

    def merge_preview(self, keep_id: int, other_id: int) -> dict[str, Any]:
        """What merging `other` into `keep` would do, changing nothing (see merge). Raises as merge does."""
        keep, other = self._merge_pair(keep_id, other_id)

        def count(sql: str) -> int:
            return self.conn.execute(sql, {"o": other_id}).fetchone()[0]

        current = {r["attribute"]: r for r in self.conn.execute(
            "SELECT attribute, value, valid_from, entity_id FROM facts WHERE entity_id IN (?, ?) AND attribute IS NOT NULL"
            " AND valid_to IS NULL AND modality = 'fact' ORDER BY valid_from, id", (keep_id, other_id))}
        clashes = [r["attribute"] for r in self.conn.execute(
            "SELECT DISTINCT a.attribute FROM facts a JOIN facts b ON a.attribute = b.attribute"
            " WHERE a.entity_id = ? AND b.entity_id = ? AND a.valid_to IS NULL AND b.valid_to IS NULL"
            " AND a.modality = 'fact' AND b.modality = 'fact'", (keep_id, other_id))]
        return {
            "keep": keep, "other": other,
            "facts": count("SELECT count(*) FROM facts WHERE entity_id = :o"),
            "book_facts": count("SELECT count(*) FROM facts f JOIN runs r ON r.id = f.run_id"
                                " WHERE f.entity_id = :o AND r.kind = 'book'"),
            "hidden_facts": count("SELECT count(*) FROM facts WHERE entity_id = :o AND party_knows_from IS NULL"),
            "aliases": [r["alias"] for r in self.conn.execute(
                "SELECT alias FROM aliases WHERE entity_id = ? ORDER BY id", (other_id,))],
            "name_known_from": self._name_known_from(other_id),
            "journal_entries": count("SELECT count(*) FROM event_entities WHERE entity_id = :o"),
            "inventory": count("SELECT count(*) FROM holdings WHERE :o IN (holder_id, item_id)")
                         + count("SELECT count(*) FROM purses WHERE holder_id = :o"),
            "character": count("SELECT count(*) FROM characters WHERE entity_id = :o") > 0,
            # Where both have a current value, the newer one stays current.
            "clashes": {a: current[a]["value"] for a in clashes},
        }

    def merge(self, keep_id: int, other_id: int) -> dict[str, Any]:
        """Fold `other` into `keep`: its facts (the book's too), names, journal entries, character
        sheet and inventory move over, and its name becomes an alias, known to the party since they
        first knew of it. Where both had a current value for an attribute, the newer stays current.
        Raises KeyError or ValueError, changing nothing, if they can't be merged (_merge_pair)."""
        keep, other = self._merge_pair(keep_id, other_id)
        name_known = self._name_known_from(other_id)
        run = self.start_run("manual", label=f"merged {other['name']} into {keep['name']}")
        with self.conn:
            # The book's facts stay on keep when the book is applied again.
            self.conn.execute(
                "UPDATE facts SET entity_id = ?, moved = moved OR run_id IN (SELECT id FROM runs WHERE kind = 'book')"
                " WHERE entity_id = ?", (keep_id, other_id))
            # A name both have keeps the earlier of the times the party learned it.
            for a in self.conn.execute("SELECT alias, run_id, party_knows_from FROM aliases WHERE entity_id = ?",
                                       (other_id,)).fetchall():
                if a["alias"].lower() != keep["name"].lower():
                    self._upsert_alias(keep_id, a["alias"], a["run_id"], a["party_knows_from"])
            self.conn.execute(
                "UPDATE OR IGNORE event_entities SET entity_id = ? WHERE entity_id = ?", (keep_id, other_id)
            )
            self.conn.execute("UPDATE characters SET entity_id = ? WHERE entity_id = ?", (keep_id, other_id))
            # What either held or defined is the one thing's now; two purses become one.
            for column in ("holder_id", "item_id"):
                self.conn.execute(f"UPDATE holdings SET {column} = ? WHERE {column} = ?", (keep_id, other_id))
            for column in ("item_id", "from_holder", "to_holder"):
                self.conn.execute(f"UPDATE inventory_log SET {column} = ? WHERE {column} = ?", (keep_id, other_id))
            purses = self.conn.execute("SELECT id, holder_id, coins FROM purses WHERE holder_id IN (?, ?)",
                                       (keep_id, other_id)).fetchall()
            if len(purses) == 2:
                total = {k: json.loads(purses[0]["coins"]).get(k, 0) + json.loads(purses[1]["coins"]).get(k, 0)
                         for k in json.loads(purses[0]["coins"]) | json.loads(purses[1]["coins"])}
                self.conn.execute("DELETE FROM purses WHERE holder_id = ?", (other_id,))
                self.conn.execute("UPDATE purses SET coins = ? WHERE holder_id = ?", (json.dumps(total), keep_id))
            else:
                self.conn.execute("UPDATE purses SET holder_id = ? WHERE holder_id = ?", (keep_id, other_id))
            self.conn.execute("DELETE FROM entities WHERE id = ?", (other_id,))
            self._settle(keep_id, run)
            if other["name"].lower() != keep["name"].lower():
                self._upsert_alias(keep_id, other["name"], run, name_known)
        return self.entity(keep_id)

    def _settle(self, entity_id: int, run_id: int) -> None:
        """Where an entity has more than one current value for an attribute (facts came to it from
        another), the newest stays current and the others end where it began. In the caller's transaction."""
        newest: dict[str, int] = {}
        for f in self.conn.execute(
            "SELECT id, attribute, valid_from FROM facts WHERE entity_id = ? AND attribute IS NOT NULL"
            " AND valid_to IS NULL AND modality = 'fact' ORDER BY attribute, valid_from DESC, id DESC",
            (entity_id,),
        ).fetchall():
            if f["attribute"] in newest:
                self.conn.execute("UPDATE facts SET valid_to = ?, closed_by_run = ? WHERE id = ?",
                                  (max(newest[f["attribute"]], f["valid_from"]), run_id, f["id"]))
            else:
                newest[f["attribute"]] = f["valid_from"]

    # -- facts ----------------------------------------------------------------

    def record(
        self,
        entity_id: int,
        statement: str,
        run_id: int,
        session: int,
        attribute: str | None = None,
        value: str | None = None,
        modality: str = "fact",
        party_knows: bool = True,
        source_id: int | None = None,
        pages: list[int] | tuple[int, ...] = (),
    ) -> dict[str, Any]:
        """Add a fact true from `session` on. A new attribute value ends the current one.

        Written into the past (a recap of earlier play) when a later value is
        already recorded, it ends where that later value begins instead.
        """
        attribute = attribute.strip().lower() if attribute else None
        closed, until = 0, None
        with self.conn:
            if attribute and modality == "fact":
                later = self.conn.execute(
                    "SELECT min(valid_from) FROM facts WHERE entity_id = ? AND attribute = ? AND modality = 'fact'"
                    " AND valid_from > ?", (entity_id, attribute, session)).fetchone()[0]
                if later is not None:
                    until = later
                else:
                    closed = self.conn.execute(
                        "UPDATE facts SET valid_to = ?, closed_by_run = ?"
                        " WHERE entity_id = ? AND attribute = ? AND valid_to IS NULL AND modality = 'fact'",
                        (session, run_id, entity_id, attribute),
                    ).rowcount
            fact_id = self.conn.execute(
                "INSERT INTO facts (campaign_id, entity_id, attribute, value, statement, modality, valid_from, valid_to,"
                " party_knows_from, source_id, pages, run_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.campaign.id, entity_id, attribute, value, statement.strip(), modality, session, until,
                 session if party_knows else None, source_id, json.dumps(sorted(set(pages))), run_id, now()),
            ).lastrowid
        return {"id": fact_id, "ended": closed}

    # What was written about play (from a session's material, in chat, by hand) can be corrected or taken
    # back; what the reference material says is changed by digesting it again, not piecemeal.
    _FROM_PLAY = "SELECT id FROM runs WHERE campaign_id = ? AND kind != 'book'"

    def _fact(self, fact_id: int, from_play: bool = False) -> sqlite3.Row | None:
        """A fact of this campaign, and with `from_play`, one written about play."""
        play = f" AND run_id IN ({self._FROM_PLAY})" if from_play else ""
        return self.conn.execute(f"SELECT * FROM facts WHERE id = ? AND campaign_id = ?{play}",
                                 [fact_id, self.campaign.id, *([self.campaign.id] if from_play else [])]).fetchone()

    def end_fact(self, fact_id: int, run_id: int, session: int) -> bool:
        if self._fact(fact_id) is None:
            return False
        with self.conn:
            return self.conn.execute(
                "UPDATE facts SET valid_to = ?, closed_by_run = ?"
                " WHERE id = ? AND campaign_id = ? AND valid_to IS NULL",
                (session, run_id, fact_id, self.campaign.id),
            ).rowcount > 0

    def retract_fact(self, fact_id: int) -> bool:
        """Delete a fact recorded by mistake, reopening the value it replaced. False if it isn't one."""
        f = self._fact(fact_id, from_play=True)
        if f is None:
            return False
        with self.conn:
            self._reopen_replaced(f)
            self.conn.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
        self._remove_orphans()
        return True

    def _reopen_replaced(self, f: sqlite3.Row) -> None:
        """The value fact `f` ended on its entity, when it was recorded, is current again. In the caller's transaction."""
        if f["attribute"]:
            self.conn.execute(
                "UPDATE facts SET valid_to = NULL, closed_by_run = NULL WHERE campaign_id = ? AND entity_id = ?"
                " AND attribute = ? AND closed_by_run = ? AND valid_to = ? AND id != ?",
                (self.campaign.id, f["entity_id"], f["attribute"], f["run_id"], f["valid_from"], f["id"]),
            )

    def move_fact(self, fact_id: int, to_id: int, run_id: int) -> bool:
        """Put a fact on the entity it's really about, keeping its dates and what the party knows; the
        book's too, which stays there when the book is applied again. A value it ended where it was is
        current again; where it goes, the newer of it and a current value stays current. False if
        there's no such fact or entity."""
        f = self._fact(fact_id)
        if f is None or self.entity(to_id) is None:
            return False
        if f["entity_id"] == to_id:
            return True
        book = self.conn.execute("SELECT kind = 'book' FROM runs WHERE id = ?", (f["run_id"],)).fetchone()[0]
        with self.conn:
            self._reopen_replaced(f)
            self.conn.execute("UPDATE facts SET entity_id = ?, moved = moved OR ? WHERE id = ?", (to_id, book, fact_id))
            self._settle(to_id, run_id)
        self._remove_orphans()
        return True

    def hidden_facts(self, entity_id: int) -> list[dict[str, Any]]:
        """Every fact about an entity the party doesn't know (yet), oldest first, whoever is asking."""
        return [_brief(dict(r, pages=json.loads(r["pages"]))) | {"from_play": r["origin"] != "book"} for r in self.conn.execute(
            f"SELECT {FACT_COLUMNS} FROM facts f JOIN runs r ON r.id = f.run_id LEFT JOIN sources s ON s.id = f.source_id"
            " WHERE f.entity_id = ? AND f.campaign_id = ? AND f.party_knows_from IS NULL ORDER BY f.valid_from, f.id",
            (entity_id, self.campaign.id))]

    def edit_fact(self, fact_id: int, statement: str | None = None, value: str | None = None) -> bool:
        """Reword a fact about play, or change its attribute's value; its dates stay. False if it isn't one."""
        f = self._fact(fact_id, from_play=True)
        if f is None:
            return False
        statement = statement.strip() if statement and statement.strip() else f["statement"]
        with self.conn:
            self.conn.execute("UPDATE facts SET statement = ?, value = ? WHERE id = ?",
                              (statement, f["value"] if value is None else value, fact_id))
            # The search index follows the text (facts_fts has no update trigger).
            self.conn.execute("INSERT INTO facts_fts(facts_fts, rowid, statement) VALUES ('delete', ?, ?)",
                              (fact_id, f["statement"]))
            self.conn.execute("INSERT INTO facts_fts(rowid, statement) VALUES (?, ?)", (fact_id, statement))
        return True

    def keep_from_party(self, fact_id: int) -> bool:
        """The party doesn't know this fact after all (it was recorded as known by mistake)."""
        if self._fact(fact_id) is None:
            return False
        with self.conn:
            return self.conn.execute(
                "UPDATE facts SET party_knows_from = NULL WHERE id = ? AND campaign_id = ? AND party_knows_from IS NOT NULL",
                (fact_id, self.campaign.id),
            ).rowcount > 0

    def delete_event(self, event_id: int) -> bool:
        """Delete a journal entry recorded by mistake. False if there's no such entry."""
        with self.conn:
            gone = self.conn.execute(
                "DELETE FROM events WHERE id = ? AND campaign_id = ?", (event_id, self.campaign.id)).rowcount > 0
        if gone:
            self._remove_orphans()
        return gone

    def edit_event(self, event_id: int, text: str | None = None, entity_ids: list[int] | None = None) -> bool:
        """Reword a journal entry, or change who it names as involved. False if there's no such entry."""
        if self.event(event_id) is None or (text is not None and not text.strip()):
            return False
        with self.conn:
            if text is not None:
                self.conn.execute("UPDATE events SET text = ? WHERE id = ?", (text.strip(), event_id))
            if entity_ids is not None:
                self.conn.execute("DELETE FROM event_entities WHERE event_id = ?", (event_id,))
                self.conn.executemany("INSERT OR IGNORE INTO event_entities (event_id, entity_id) VALUES (?, ?)",
                                      [(event_id, e) for e in entity_ids])
        if entity_ids is not None:
            self._remove_orphans()
        return True

    def party_learned(self, fact_id: int, session: int) -> bool:
        if self._fact(fact_id) is None:
            return False
        with self.conn:
            return self.conn.execute(
                "UPDATE facts SET party_knows_from = ? WHERE id = ? AND campaign_id = ?"
                " AND (party_knows_from IS NULL OR party_knows_from > ?)",
                (session, fact_id, self.campaign.id, session),
            ).rowcount > 0

    # -- events ---------------------------------------------------------------

    def event(self, event_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT id, session, position, text FROM events WHERE id = ? AND campaign_id = ?",
                                (event_id, self.campaign.id)).fetchone()
        return dict(row) if row else None

    def _place(self, session: int, before: int | None) -> int:
        """A free position in `session`: just before entry `before` (which must be in it; the
        entries from there on move down one), or after its last entry. In the caller's transaction."""
        if before is None:
            row = self.conn.execute("SELECT coalesce(max(position), 0) + 1 FROM events WHERE campaign_id = ? AND session = ?",
                                    (self.campaign.id, session)).fetchone()
            return row[0]
        at = self.event(before)
        assert at is not None and at["session"] == session
        self.conn.execute("UPDATE events SET position = position + 1 WHERE campaign_id = ? AND session = ? AND position >= ?",
                          (self.campaign.id, session, at["position"]))
        return at["position"]

    def add_event(self, text: str, session: int, run_id: int, entity_ids: list[int] = (),
                  before: int | None = None) -> int:
        """Log an entry in `session`: after its last one, or just before entry `before` (in that session)."""
        with self.conn:
            event_id = self.conn.execute(
                "INSERT INTO events (campaign_id, session, position, text, run_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (self.campaign.id, session, self._place(session, before), text.strip(), run_id, now()),
            ).lastrowid
            self.conn.executemany(
                "INSERT OR IGNORE INTO event_entities (event_id, entity_id) VALUES (?, ?)",
                [(event_id, e) for e in entity_ids],
            )
        return event_id

    def move_event(self, event_id: int, session: int, before: int | None = None) -> bool:
        """Put an entry at the end of `session`, or just before entry `before` (in that session)."""
        if self.event(event_id) is None or before == event_id:
            return False
        with self.conn:
            self.conn.execute("UPDATE events SET position = 0 WHERE id = ?", (event_id,))  # out of the way
            self.conn.execute("UPDATE events SET session = ?, position = ? WHERE id = ?",
                              (session, self._place(session, before), event_id))
        return True

    def events(self, session: int | None = None, entity_id: int | None = None, limit: int = 500) -> list[dict[str, Any]]:
        sql = (
            "SELECT ev.id, ev.session, ev.position, ev.text, (SELECT json_group_array(json_object('id', e.id, 'name', e.name))"
            " FROM event_entities x JOIN entities e ON e.id = x.entity_id WHERE x.event_id = ev.id) AS entities"
            " FROM events ev WHERE ev.campaign_id = ?"
        )
        params: list[Any] = [self.campaign.id]
        if session is not None:
            sql += " AND ev.session = ?"
            params.append(session)
        if entity_id is not None:
            sql += " AND ev.id IN (SELECT event_id FROM event_entities WHERE entity_id = ?)"
            params.append(entity_id)
        sql += " ORDER BY ev.session DESC, ev.position DESC LIMIT ?"
        params.append(limit)
        rows = [dict(r) for r in self.conn.execute(sql, params)]
        for r in rows:
            r["entities"] = json.loads(r["entities"])
        return list(reversed(rows))

    # -- reading --------------------------------------------------------------

    def _visible(self, as_of: int | None) -> tuple[str, list[Any]]:
        """Spoiler filter: in a player campaign, only facts the party knew by `as_of`."""
        if not self.campaign.spoiler_safe:
            return "", []
        return " AND f.party_knows_from IS NOT NULL AND f.party_knows_from <= ?", [
            self.now if as_of is None else as_of
        ]

    def facts(self, entity_id: int, as_of: int | None = None) -> list[dict[str, Any]]:
        """Every visible fact about an entity, oldest first. With `as_of`, nothing later."""
        clause, params = self._visible(as_of)
        sql = (
            f"SELECT {FACT_COLUMNS} FROM facts f JOIN runs r ON r.id = f.run_id"
            " LEFT JOIN sources s ON s.id = f.source_id WHERE f.entity_id = ?" + clause
        )
        if as_of is not None:
            sql += " AND f.valid_from <= ?"
            params.append(as_of)
        sql += " ORDER BY f.valid_from, f.id"
        rows = [dict(r) for r in self.conn.execute(sql, [entity_id, *params])]
        for r in rows:
            r["pages"] = json.loads(r["pages"])
            if as_of is not None and r["valid_to"] is not None and r["valid_to"] > as_of:
                r["valid_to"] = None  # hadn't ended yet at that point
        return rows

    def view(self, entity_id: int, as_of: int | None = None) -> dict[str, Any] | None:
        """An entity as of a session (default: now): what's true, what was, and what might be."""
        e = self.entity(entity_id)
        if e is None:
            return None
        facts = self.facts(entity_id, as_of)
        events = [ev for ev in self.events(entity_id=entity_id) if as_of is None or ev["session"] <= as_of]
        # The party's own characters are never a spoiler, even before anything has happened to them.
        if self.campaign.spoiler_safe and not facts and not events and e["kind"] != "pc":
            return None
        cur = [f for f in facts if f["valid_to"] is None and f["modality"] == "fact"]
        if held := self.held_by(entity_id):
            e["held_by"] = held
        e.update(
            as_of=self.now if as_of is None else as_of,
            current={f["attribute"]: f["value"] for f in cur if f["attribute"] and f["attribute"] not in BULKY},
            facts=[_brief(f) for f in cur],
            past=[_brief(f) for f in facts if f["valid_to"] is not None],
            possible=[_brief(f) for f in facts if f["modality"] != "fact" and f["valid_to"] is None],
            events=[{"session": ev["session"], "text": ev["text"]} for ev in events][-20:],
            summary=self.cached_summary(entity_id) if as_of is None else None,
        )
        return e

    def held_by(self, entity_id: int) -> list[dict[str, Any]]:
        """Who in the party's inventory has this item: [{"holder": "Agrippa", "qty": 1}], the party's own as "the party"."""
        rows = self.conn.execute(
            "SELECT coalesce(e.name, 'the party') AS holder, sum(h.qty) AS qty FROM holdings h"
            " LEFT JOIN entities e ON e.id = h.holder_id WHERE h.item_id = ? AND h.campaign_id = ?"
            " GROUP BY h.holder_id ORDER BY min(h.id)", (entity_id, self.campaign.id))
        return [dict(r) for r in rows]

    def attribute_values(self, entity_id: int, attribute: str) -> list[str]:
        """The current values of one attribute, as this viewer may see them (a stat block, read-aloud text)."""
        return [f["value"] for f in self.facts(entity_id) if f["attribute"] == attribute
                and f["valid_to"] is None and f["modality"] == "fact" and f["value"]]

    def stat_block(self, entity_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """The stat block to run a creature with, and the entity it's from: the creature's own (the
        latest, if the book gives several), or else the one it uses ("Aetala (NG veteran)": the
        veteran's), followed a few steps at most. None if neither is in this viewer's material."""
        seen: set[int] = set()
        e = self.entity(entity_id)
        while e is not None and e["id"] not in seen and len(seen) < 4:
            seen.add(e["id"])
            if blocks := self.attribute_values(e["id"], "stat_block"):
                return json.loads(blocks[-1]), e
            uses = self.attribute_values(e["id"], USES_STAT_BLOCK)
            if not uses:
                return None
            e = next((hit for n in _singulars(uses[-1].strip()) if (hit := self.creature(n, exclude=seen))), None)
        return None

    def list(self, kind: str | None = None, q: str | None = None, in_play: bool = False) -> list[dict[str, Any]]:
        """Entities with their current attributes and fact counts, what each is (`description`) and
        the last thing that happened to it in play (`latest`: {session, text}).

        `in_play` keeps only those the table has touched (any fact or event
        that didn't come from the book).
        """
        clause, params = self._visible(None)
        sql = (
            "SELECT e.id, e.kind, e.name,"
            f" (SELECT group_concat(alias, '; ') FROM aliases WHERE entity_id = e.id{self._alias_filter}) AS aliases,"
            f" (SELECT count(*) FROM facts f WHERE f.entity_id = e.id AND f.valid_to IS NULL{clause}) AS current_facts,"
            f" (SELECT count(*) FROM facts f WHERE f.entity_id = e.id AND f.valid_to IS NOT NULL{clause}) AS past_facts,"
            " (SELECT count(*) FROM facts f JOIN runs r ON r.id = f.run_id WHERE f.entity_id = e.id AND r.kind != 'book')"
            " + (SELECT count(*) FROM event_entities WHERE entity_id = e.id) AS table_activity,"
            f" (SELECT json_group_object(f.attribute, f.value) FROM facts f WHERE f.entity_id = e.id"
            f"  AND f.valid_to IS NULL AND f.attribute IS NOT NULL AND f.attribute NOT IN {tuple(BULKY)}"
            f"  AND f.modality = 'fact'{clause}) AS attrs,"
            # What it is: the book's description of it (the first thing the book says), else the first
            # thing play said about it.
            f" (SELECT f.statement FROM facts f JOIN runs r ON r.id = f.run_id WHERE f.entity_id = e.id"
            f"  AND f.valid_to IS NULL AND f.attribute IS NULL AND f.modality = 'fact'"
            f"  AND f.statement NOT LIKE '{TREASURE}%'{clause}"
            "  ORDER BY r.kind = 'book' DESC, f.valid_from, f.id LIMIT 1) AS description,"
            # The last thing that happened to it in play: a journal entry it's in, or something recorded.
            " (SELECT json_object('session', n, 'text', t) FROM ("
            "   SELECT ev.session AS n, ev.created_at AS at, ev.text AS t FROM events ev"
            "    JOIN event_entities x ON x.event_id = ev.id WHERE x.entity_id = e.id"
            "   UNION ALL SELECT f.valid_from, f.created_at, f.statement FROM facts f JOIN runs r ON r.id = f.run_id"
            f"   WHERE f.entity_id = e.id AND r.kind != 'book' AND coalesce(f.attribute, '') NOT IN {tuple(BULKY)}{clause}"
            "  ) ORDER BY n DESC, at DESC LIMIT 1) AS latest"
            " FROM entities e WHERE e.campaign_id = ?"
        )
        args = params * 5 + [self.campaign.id]  # one per {clause} above
        if kind:
            sql += " AND e.kind = ?"
            args.append(kind)
        if q:
            sql += (f" AND (e.name LIKE ? OR e.id IN (SELECT entity_id FROM aliases WHERE alias LIKE ?{self._alias_filter})"
                    f" OR e.id IN (SELECT f.entity_id FROM facts f WHERE f.statement LIKE ?{clause}))")
            args += [f"%{q}%"] * 3 + params
        sql += " ORDER BY e.kind, e.name"
        out = []
        for r in self.conn.execute(sql, args):
            d = dict(r)
            if self.campaign.spoiler_safe and d["kind"] != "pc" and not (
                d["current_facts"] or d["past_facts"] or d["table_activity"]
            ):
                continue
            if in_play and not d["table_activity"]:
                continue
            d["aliases"] = d["aliases"].split("; ") if d["aliases"] else []
            d["current"] = json.loads(d.pop("attrs") or "{}")
            d["latest"] = json.loads(d["latest"]) if d["latest"] else None
            out.append(d)
        return out

    def lookup(self, name: str, as_of: int | None = None, limit: int = 3) -> list[dict[str, Any]]:
        """Find entities by name or alias, then by partial name, then by what's said about them."""
        hit = self.resolve(name)
        ids = [hit["id"]] if hit else []
        if not ids:
            ids = [r["id"] for r in self.list(q=name)][:limit]
        if not ids:
            from .db import fts_query

            if q := fts_query(name):
                # Only facts this viewer may see, or the search itself would give secrets away.
                clause, params = self._visible(as_of)
                ids = list(dict.fromkeys(r["entity_id"] for r in self.conn.execute(
                    "SELECT f.entity_id FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid"
                    f" WHERE facts_fts MATCH ? AND f.campaign_id = ?{clause} ORDER BY bm25(facts_fts) LIMIT 30",
                    (q, self.campaign.id, *params),
                )))[:limit]
        return [v for v in (self.view(i, as_of) for i in ids) if v]

    # -- the world as a wiki -----------------------------------------------------

    def _visible_entities(self) -> tuple[str, list[Any]]:
        """SQL condition on entities `e`, and its parameters: what this viewer may know the world has
        (as list() decides)."""
        if not self.campaign.spoiler_safe:
            return "", []
        clause, params = self._visible(None)
        return (f" AND (e.kind = 'pc' OR EXISTS (SELECT 1 FROM facts f WHERE f.entity_id = e.id{clause})"
                " OR EXISTS (SELECT 1 FROM event_entities x WHERE x.entity_id = e.id))", params)

    def links(self) -> dict[str, Any]:
        """Which words in running text link to which entity, for this viewer: `links` maps each name
        as written to an entity id, and `entities` says what each linked entity is.

        Only what this viewer may see: an entity they don't know of, or a name they don't know it
        by, is never a link. Its own name wins over another's alias; an alias several things share
        links to none of them.
        """
        visible, params = self._visible_entities()
        rows = self.conn.execute(f"SELECT e.id, e.kind, e.name FROM entities e WHERE e.campaign_id = ?{visible}",
                                 (self.campaign.id, *params)).fetchall()
        entities = {r["id"]: {"name": r["name"], "kind": r["kind"]} for r in rows}
        rank = {k: i for i, k in enumerate(_LINK_ORDER)}
        links: dict[str, int] = {}
        for r in sorted(rows, key=lambda r: (rank.get(r["kind"], len(rank)), r["id"])):
            for handle in {h for h in (r["name"].strip(), _link_handle(r["name"])) if h and len(h) >= 2}:
                links.setdefault(handle, r["id"])
        owners: dict[str, set[int]] = {}
        for a in self.conn.execute(
            f"SELECT entity_id, alias FROM aliases WHERE entity_id IN (SELECT id FROM entities WHERE campaign_id = ?)"
            f"{self._alias_filter}", (self.campaign.id,)):
            if a["entity_id"] in entities and (handle := _link_handle(a["alias"])):
                owners.setdefault(handle, set()).add(a["entity_id"])
        for handle, ids in owners.items():
            if handle not in links and len(ids) == 1:
                links[handle] = next(iter(ids))
        return {"links": links, "entities": entities}

    @staticmethod
    def link_pattern(links: dict[str, int]) -> re.Pattern[str] | None:
        """The names in `links` as one pattern, longest first, so "Temple of the Oracle" links to the
        temple and not to the Oracle. The app's pages link text with the same rule (wiki.js)."""
        if not links:
            return None
        names = sorted(links, key=len, reverse=True)
        return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in names) + r")(?!\w)")

    def mentions(self, entity_id: int, most: int = 40) -> dict[str, Any]:
        """Where else this viewer reads this entity's name: what's said about other entities, and
        session recaps. A name counts where it would be a link to this entity."""
        index = self.links()
        links = index["links"]
        handles = [h for h, i in links.items() if i == entity_id]
        if not handles:
            return {"entities": [], "sessions": [], "more": 0}
        pattern = self.link_pattern(links)
        names_it = lambda text: any(links.get(m.group(0)) == entity_id for m in pattern.finditer(text))  # noqa: E731
        clause, params = self._visible(None)
        phrases = " OR ".join('"' + h.replace('"', " ") + '"' for h in handles)
        found: dict[int, None] = {}
        for r in self.conn.execute(
            "SELECT f.entity_id, f.statement FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid"
            f" WHERE facts_fts MATCH ? AND f.campaign_id = ? AND f.entity_id != ?{clause}"
            f" AND coalesce(f.attribute, '') NOT IN {tuple(BULKY)} ORDER BY f.id",
            (phrases, self.campaign.id, entity_id, *params),
        ):
            if r["entity_id"] in index["entities"] and r["entity_id"] not in found and names_it(r["statement"]):
                found[r["entity_id"]] = None
        others = sorted(({"id": i, **index["entities"][i]} for i in found), key=lambda e: e["name"].lower())
        sessions = [
            {"number": r["number"], "title": r["title"], "kind": r["kind"]}
            for r in self.conn.execute(
                "SELECT number, title, kind, summary FROM sessions WHERE campaign_id = ? ORDER BY number",
                (self.campaign.id,))
            if names_it(r["summary"] or "")
        ]
        return {"entities": others[:most], "sessions": sessions, "more": max(0, len(others) - most)}

    def session_changes(self, number: int) -> dict[str, Any]:
        """What a session changed, as this viewer may see it: by entity, the facts that began, ended,
        or that the party learned then; and what the party's inventory gained, lost and spent."""
        clause, params = self._visible(None)
        rows = self.conn.execute(
            f"SELECT {FACT_COLUMNS}, e.name AS entity, e.kind AS entity_kind FROM facts f"
            " JOIN entities e ON e.id = f.entity_id JOIN runs r ON r.id = f.run_id"
            " LEFT JOIN sources s ON s.id = f.source_id WHERE f.campaign_id = ?"
            " AND (f.valid_from = ? OR f.valid_to = ? OR (f.party_knows_from = ? AND f.valid_from < ?))"
            f" AND coalesce(f.attribute, '') NOT IN {tuple(BULKY)} AND coalesce(f.attribute, '') != ?{clause}"
            " ORDER BY f.id",
            (self.campaign.id, number, number, number, number, USES_STAT_BLOCK, *params),
        ).fetchall()
        changes: dict[int, dict[str, Any]] = {}
        for r in rows:
            c = changes.setdefault(r["entity_id"], {"id": r["entity_id"], "name": r["entity"], "kind": r["entity_kind"],
                                                    "began": [], "ended": [], "learned": []})
            f = {"id": r["id"], "statement": r["statement"], "attribute": r["attribute"], "value": r["value"],
                 "modality": r["modality"], "party_knows": r["party_knows_from"] is not None}
            if r["valid_from"] == number:
                c["began"].append(f | {"ended_too": r["valid_to"] == number})
            elif r["valid_to"] == number:
                c["ended"].append(f)
            else:
                c["learned"].append(f)
        inventory = [r["text"] for r in self.conn.execute(
            "SELECT text FROM inventory_log WHERE campaign_id = ? AND session = ? ORDER BY id", (self.campaign.id, number))]
        rank = {k: i for i, k in enumerate(_LINK_ORDER)}
        return {"changes": sorted(changes.values(), key=lambda c: (rank.get(c["kind"], len(rank)), c["name"].lower())),
                "inventory": inventory}

    # -- the order of sessions ---------------------------------------------------

    def _can_renumber(self) -> None:
        """Sessions can't be renumbered under an ingest: what it reads and proposes is dated to its number."""
        if pending := self.store.pending_ingests(self.campaign):
            jobs = ", ".join(f"{j['id']} (session {j['session']})" for j in pending)
            raise ValueError(f"an ingest is waiting to be read or reviewed: job {jobs}. Apply or cancel it first,"
                             " then reorder")

    def open_session_before(self, number: int) -> None:
        """Make room for a session just before session `number`: it and every later session move one
        on, with everything dated to them. Raises ValueError if sessions can't be renumbered now."""
        self._can_renumber()
        later = [x["number"] for x in self.store.sessions(self.campaign) if x["number"] >= number]
        self.store.renumber_sessions(self.campaign, {n: n + 1 for n in later})

    def delete_session(self, number: int, confirm: bool = True) -> dict[str, Any]:
        """Take session `number` out of the campaign as if it had never been played: its record and
        uploads, its journal entries, the facts and names that began in it. What ended in it is true
        again (until a later session replaced it), and what the party learned in it they don't know.
        The inventory isn't played back: what the party holds stays, and the session's log lines go
        to the session before. Every later session moves one number down, with everything dated to it.

        Returns what it removes (or, without `confirm`, would remove) and the renumbering. Raises
        KeyError if there's no such session, ValueError if sessions can't be renumbered now."""
        if number < 1 or not any(x["number"] == number for x in self.store.sessions(self.campaign)):
            raise KeyError(f"no session {number}")
        self._can_renumber()
        cid, conn = self.campaign.id, self.conn

        def count(sql: str, *args: Any) -> int:
            return conn.execute(sql, (cid, *args)).fetchone()[0]

        ingests = [r for r in conn.execute(
            "SELECT id, source_id FROM runs WHERE campaign_id = ? AND kind = 'ingest' AND session = ?", (cid, number))]
        out: dict[str, Any] = {
            "session": number,
            "facts": count("SELECT count(*) FROM facts WHERE campaign_id = ? AND valid_from = ?", number),
            "reopened": count("SELECT count(*) FROM facts WHERE campaign_id = ? AND valid_to = ? AND valid_from < ?",
                              number, number),
            "unlearned": count("SELECT count(*) FROM facts WHERE campaign_id = ? AND party_knows_from = ?"
                               " AND valid_from < ?", number, number),
            "events": count("SELECT count(*) FROM events WHERE campaign_id = ? AND session = ?", number),
            "uploads": len(ingests),
            "inventory": count("SELECT count(*) FROM inventory_log WHERE campaign_id = ? AND session = ?", number),
            "renumbered": {n: n - 1 for n in sorted(x["number"] for x in self.store.sessions(self.campaign)) if n > number},
        }
        if not confirm:
            return out
        with conn:
            # What ended in it is true again, until whatever replaced it later on.
            for f in conn.execute(
                "SELECT id, entity_id, attribute FROM facts WHERE campaign_id = ? AND valid_to = ? AND valid_from < ?",
                (cid, number, number),
            ).fetchall():
                after = conn.execute(
                    "SELECT valid_from, run_id FROM facts WHERE campaign_id = ? AND entity_id = ? AND attribute = ?"
                    " AND valid_from > ? ORDER BY valid_from, id LIMIT 1",
                    (cid, f["entity_id"], f["attribute"], number),
                ).fetchone() if f["attribute"] else None
                conn.execute("UPDATE facts SET valid_to = ?, closed_by_run = ? WHERE id = ?",
                             (after["valid_from"] if after else None, after["run_id"] if after else None, f["id"]))
            conn.execute("DELETE FROM facts WHERE campaign_id = ? AND valid_from = ?", (cid, number))
            conn.execute("UPDATE facts SET party_knows_from = NULL WHERE campaign_id = ? AND party_knows_from = ?",
                         (cid, number))
            conn.execute("UPDATE aliases SET party_knows_from = NULL WHERE party_knows_from = ?"
                         " AND entity_id IN (SELECT id FROM entities WHERE campaign_id = ?)", (number, cid))
            conn.execute("DELETE FROM events WHERE campaign_id = ? AND session = ?", (cid, number))
            conn.execute("UPDATE inventory_log SET session = ? WHERE campaign_id = ? AND session = ?",
                         (number - 1, cid, number))
            # Its uploads go, with their text; a chat that wrote in it keeps what it wrote elsewhere.
            for r in ingests:
                conn.execute("DELETE FROM runs WHERE id = ?", (r["id"],))
                if r["source_id"] is not None:
                    conn.execute("DELETE FROM sources WHERE id = ? AND campaign_id = ?", (r["source_id"], cid))
            conn.execute(
                "DELETE FROM runs WHERE campaign_id = ? AND session = ? AND kind != 'book'"
                " AND NOT EXISTS (SELECT 1 FROM facts WHERE run_id = runs.id OR closed_by_run = runs.id)"
                " AND NOT EXISTS (SELECT 1 FROM aliases WHERE run_id = runs.id)"
                " AND NOT EXISTS (SELECT 1 FROM events WHERE run_id = runs.id)", (cid, number))
            conn.execute("UPDATE runs SET session = ? WHERE campaign_id = ? AND session = ? AND kind != 'book'",
                         (number - 1, cid, number))
            conn.execute("DELETE FROM jobs WHERE campaign_id = ? AND kind = 'ingest' AND json_extract(input, '$.session') = ?",
                         (cid, number))
            conn.execute("DELETE FROM sessions WHERE campaign_id = ? AND number = ?", (cid, number))
        self.store.renumber_sessions(self.campaign, out["renumbered"])
        out["entities_removed"] = self._remove_orphans()
        return out

    def move_session(self, number: int, before: int | None = None) -> dict[int, int]:
        """Put session `number` just before session `before` (or after every other), with everything
        dated to it. The sessions trade numbers among themselves, so each keeps its place in the
        order but this one. Returns the renumbering (old -> new). Raises ValueError, changing
        nothing, if a fact would end before it began, or if sessions can't be renumbered now."""
        self._can_renumber()
        order = [x["number"] for x in self.store.sessions(self.campaign)]
        slots = list(order)
        order.remove(number)
        order.insert(order.index(before) if before is not None else len(order), number)
        moves = {old: new for old, new in zip(order, slots) if old != new}
        renumber = lambda n: moves.get(n, n)  # noqa: E731
        backwards = [
            r for r in self.conn.execute(
                "SELECT f.id, f.statement, f.valid_from, f.valid_to, e.name FROM facts f"
                " JOIN entities e ON e.id = f.entity_id WHERE f.campaign_id = ? AND f.valid_to IS NOT NULL"
                " ORDER BY f.id", (self.campaign.id,))
            if renumber(r["valid_from"]) > renumber(r["valid_to"])
        ]
        if backwards:
            raise ValueError(
                "that would end facts before they began: " + "; ".join(
                    f"fact {r['id']} about {r['name']} ({r['statement']!r}) is true from session {r['valid_from']}"
                    f" to {r['valid_to']}" for r in backwards[:10])
                + (f"; and {len(backwards) - 10} more" if len(backwards) > 10 else "")
                + ". Correct those facts' sessions first (retract and record them again), then move it")
        self.store.renumber_sessions(self.campaign, moves)
        return moves

    def timeline(self, entity_id: int) -> list[dict[str, Any]]:
        """What changed for an entity, session by session: facts starting and ending, and events."""
        items: list[dict[str, Any]] = []
        for f in self.facts(entity_id):
            items.append({"session": f["valid_from"], "change": "began", **_brief(f)})
            if f["valid_to"] is not None:
                items.append({"session": f["valid_to"], "change": "ended", **_brief(f)})
        for ev in self.events(entity_id=entity_id):
            items.append({"session": ev["session"], "change": "event", "statement": ev["text"]})
        # What the party did with it, or with what they were carrying.
        for row in self.conn.execute(
            "SELECT session, text FROM inventory_log WHERE campaign_id = ? AND ? IN (item_id, from_holder, to_holder)"
            " ORDER BY id", (self.campaign.id, entity_id),
        ):
            items.append({"session": row["session"], "change": "event", "statement": row["text"]})
        order = {"ended": 0, "began": 1, "event": 2}
        return sorted(items, key=lambda i: (i["session"], order[i["change"]]))

    # -- the book's starting state ---------------------------------------------

    def apply_book(self, source_id: int, entities: list[dict[str, Any]], key: str | None = None) -> int | None:
        """Make a source's digest catalog the state of the world before play (session 0).

        Idempotent: does nothing if this digest (`key`) is already applied.
        When the catalog changes, the old book facts are replaced, but what
        the table did to them carries over: a book fact the table ended, or
        that the party learned, keeps that history if the new catalog still
        says the same thing. Entities are matched by name (see _match_book_entry),
        so table facts stay attached too, and a book fact the table moved to
        another entity (move_fact, merge) goes back to it.
        """
        key = None if key is None else f"{key}/apply{APPLY_VERSION}"
        old = self.conn.execute(
            "SELECT id, input_key FROM runs WHERE kind = 'book' AND source_id = ?", (source_id,)
        ).fetchall()
        if key is not None and len(old) == 1 and old[0]["input_key"] == key:
            return None
        carried = {
            (r["name"].lower(), r["statement"]): r
            for r in self.conn.execute(
                "SELECT e.name, f.statement, f.valid_to, f.closed_by_run, f.party_knows_from FROM facts f"
                " JOIN entities e ON e.id = f.entity_id"
                " JOIN runs r ON r.id = f.run_id WHERE r.kind = 'book' AND r.source_id = ?"
                " AND (f.valid_to IS NOT NULL OR f.party_knows_from IS NOT NULL)",
                (source_id,),
            )
        }
        # Book facts the table moved to another entity (move_fact, merge) go back there, by what they say.
        moved: dict[str, list[sqlite3.Row]] = {}
        for r in self.conn.execute(
            "SELECT f.entity_id, f.statement, f.valid_to, f.closed_by_run, f.party_knows_from FROM facts f"
            " JOIN runs r ON r.id = f.run_id WHERE r.kind = 'book' AND r.source_id = ? AND f.moved ORDER BY f.id",
            (source_id,),
        ):
            moved.setdefault(r["statement"], []).append(r)
        # Whether the party knows the book's names, as play left it: learned, or kept from them.
        names_known = {
            (r["name"].lower(), r["alias"].lower()): r["party_knows_from"]
            for r in self.conn.execute(
                "SELECT e.name, a.alias, a.party_knows_from FROM aliases a JOIN entities e ON e.id = a.entity_id"
                " JOIN runs r ON r.id = a.run_id WHERE r.kind = 'book' AND r.source_id = ?", (source_id,),
            )
        }
        src = self.store.source(source_id)
        with self.conn:
            self.conn.execute("DELETE FROM runs WHERE kind = 'book' AND source_id = ?", (source_id,))
            run = self.conn.execute(
                "INSERT INTO runs (campaign_id, kind, session, source_id, input_key, label, created_at)"
                " VALUES (?, 'book', 0, ?, ?, ?, ?)",
                (self.campaign.id, source_id, key, src["title"], now()),
            ).lastrowid
        known = not src["dm_only"]
        for item in entities:
            pages = item.get("pages", [])
            facts: list[dict[str, Any]] = [{"statement": x} for x in ([item["summary"]] if item.get("summary") else [])]
            facts += [{"statement": x} for x in item.get("facts", [])]
            facts += [{"statement": f"{TREASURE}{t}"} for t in item.get("treasure") or []]
            if sb := item.get("stat_block"):
                facts.append({"statement": f"Stat block: AC {sb['armor_class']}, HP {sb['hit_points']}"
                              + (f", CR {sb['challenge']}" if sb.get("challenge") else ""),
                              "attribute": "stat_block", "value": json.dumps(sb)})
            if (uses := item.get("stat_block_of")) and not item.get("stat_block"):
                facts.append({"statement": f"Uses the {uses} stat block", "attribute": USES_STAT_BLOCK, "value": uses})
            if text := item.get("read_aloud"):
                facts.append({"statement": f"Read aloud: {text}", "attribute": "read_aloud", "value": text})
            for fact in facts:
                fact["moved"] = (moved.get(fact["statement"].strip()) or [None]).pop(0)
            e = self._match_book_entry(item)
            if e is None:
                # An entry the table merged away: it's the one everything it says was moved to.
                to = {f["moved"]["entity_id"] if f["moved"] else None for f in facts}
                e = self.entity(to.pop()) if len(to) == 1 and None not in to else None
            e = e or self._new_entity(item["name"], item["kind"])
            key_alias = [item["area_key"]] if item.get("area_key") else []
            for alias in (item["name"], *item.get("aliases", []), *key_alias):
                self.add_alias(e["id"], alias, run, names_known.get((e["name"].lower(), alias.strip().lower()),
                                                                    0 if known else None))
            for fact in facts:
                prev = fact.pop("moved")
                on = self.entity(prev["entity_id"]) if prev else None
                if on is None:
                    on, prev = e, carried.get((e["name"].lower(), fact["statement"].strip()))
                r = self.record(on["id"], fact["statement"], run, 0, attribute=fact.get("attribute"),
                                value=fact.get("value"), party_knows=known, source_id=source_id, pages=pages)
                if prev:
                    with self.conn:
                        self.conn.execute(
                            "UPDATE facts SET valid_to = ?, closed_by_run = ?,"
                            " party_knows_from = coalesce(party_knows_from, ?), moved = ? WHERE id = ?",
                            (prev["valid_to"], prev["closed_by_run"], prev["party_knows_from"], int(on is not e), r["id"]),
                        )
        self._remove_orphans()
        return run

    def _match_book_entry(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """The existing entity a book catalog entry is, if any: one of the same kind of thing
        whose own name is the entry's name or one of its naming aliases, or else the one
        entity that has the entry's name as a naming alias.

        Aliases are never matched to aliases. Descriptions like "the Titan" are shared by
        many things, and matching on them chained the whole book into a few entities.
        """
        family = _family(item["kind"])
        names = [item["name"], *(a for a in item.get("aliases", []) if _naming(a))]
        found = [r["id"] for name in names for r in self.conn.execute(
            "SELECT id, kind FROM entities WHERE campaign_id = ? AND name = ? COLLATE NOCASE",
            (self.campaign.id, name.strip()),
        ) if _family(r["kind"]) == family]
        # The same name with another epithet, or other punctuation.
        keys = _name_keys(item["name"])
        prefix = min(keys, key=len).split()[0] if keys else ""
        found += [r["id"] for r in self.conn.execute(
            "SELECT id, kind, name FROM entities WHERE campaign_id = ? AND name LIKE ?",
            (self.campaign.id, f"{prefix}%"),
        ) if _family(r["kind"]) == family and _name_keys(r["name"]) & keys] if prefix else []
        if found:
            # The oldest, so that copies an earlier apply made under other rules are left
            # without book facts, and go (unless the table has said something about them).
            return self.entity(min(found))
        if _naming(item["name"]):
            rows = [r for r in self.conn.execute(
                "SELECT DISTINCT e.id, e.kind FROM entities e JOIN aliases a ON a.entity_id = e.id"
                " WHERE e.campaign_id = ? AND a.alias = ?", (self.campaign.id, item["name"].strip()),
            ) if _family(r["kind"]) == family]
            if len(rows) == 1:
                return self.entity(rows[0]["id"])
        return None

    def _new_entity(self, name: str, kind: str) -> dict[str, Any]:
        with self.conn:
            entity_id = self.conn.execute(
                "INSERT INTO entities (campaign_id, kind, name, created_at) VALUES (?, ?, ?, ?)",
                (self.campaign.id, kind, name.strip(), now()),
            ).lastrowid
        return self.entity(entity_id)

    # -- synthesized summaries --------------------------------------------------

    def summary_key(self, entity_id: int) -> str:
        e = self.entity(entity_id)
        facts = [
            (f["statement"], f["modality"], f["valid_from"], f["valid_to"], _origin(f))
            for f in self.facts(entity_id)
        ]
        events = [(ev["session"], ev["text"]) for ev in self.events(entity_id=entity_id)]
        # The names it goes by are in the summary's prompt: a name the party doesn't know mustn't reach theirs.
        blob = json.dumps([SUMMARY_VERSION, e["name"], e["aliases"], facts, events], ensure_ascii=False)
        return hashlib.sha256(blob.encode()).hexdigest()

    def cached_summary(self, entity_id: int) -> str | None:
        row = self.conn.execute("SELECT text FROM summaries WHERE key = ?", (self.summary_key(entity_id),)).fetchone()
        return row["text"] if row else None

    def synthesize(self, entity_id: int, client: Any = None) -> str:
        """Write (or reuse) a summary from everything known about an entity, past and present."""
        key = self.summary_key(entity_id)
        if cached := self.cached_summary(entity_id):
            return cached
        from . import budget  # the API client, only when a summary is written

        v = self.view(entity_id)
        prompt = json.dumps({k: v[k] for k in ("name", "kind", "aliases", "current", "facts", "past", "possible", "events")},
                            ensure_ascii=False, indent=1)
        client = client or budget.client()
        with client.beta.messages.stream(
            model=SUMMARY_MODEL,
            max_tokens=4000,
            system=SUMMARY_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            thinking={"type": "adaptive"},
            output_config={"effort": "low"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            msg = stream.get_final_message()
        if msg.stop_reason == "refusal":
            raise RuntimeError("Claude declined to summarize this entity")
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO summaries (key, text, created_at) VALUES (?, ?, ?)", (key, text, now())
            )
        return text


SUMMARY_SYSTEM = """\
You write the summary line for one person, place or thing in a tabletop RPG
campaign record, for the game master. You get every fact known about it,
each with the sessions it was true for (session 0 is before play began) and
its source, plus the events it was part of.

Write 2-4 sentences: its situation now first, then the history that matters.
Where the table has diverged from the book (a book fact that has since been
superseded), say so briefly. Use only the facts given. Plain text, no
headings or lists.
"""


def _origin(f: dict[str, Any]) -> str:
    if f["origin"] == "book" or f["source"]:
        return f["source"] or "book"
    return {"ingest": f"session {f['run_session']}", "chat": "chat", "manual": "edited by hand"}.get(f["origin"], f["origin"])


def _page_list(pages: list[int], most: int = 6) -> str:
    shown = ", ".join(map(str, pages[:most]))
    return shown if len(pages) <= most else f"{shown} (+{len(pages) - most} more)"


def _brief(f: dict[str, Any]) -> dict[str, Any]:
    out = {
        "fact_id": f["id"],
        "statement": f["statement"],
        "sessions": f"{f['valid_from']}-{'' if f['valid_to'] is None else f['valid_to']}",
        "source": _origin(f) + (f" p. {_page_list(f['pages'])}" if f["pages"] else ""),
    }
    if f["attribute"]:
        out["attribute"] = f["attribute"]
    if f["modality"] != "fact":
        out["modality"] = f["modality"]
    if f["party_knows_from"] is None:
        out["party_knows"] = False
    return out
