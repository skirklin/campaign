"""Tools over the campaign store, shared by the built-in agent and the MCP server.

`build_tools` returns plain functions bound to one campaign. Docstrings are
the tool descriptions the model sees, so they say when to use each tool, not
just what it does.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from pydantic import ValidationError

from . import dndbeyond, encounters, tables
from . import rules as srd
from .charsheet import Bonus, CharacterFile, FullSheet, ItemMechanics, SpellInfo, merge_patch
from .db import Campaign, Store
from .inventory import Inventory, InventoryError
from .spells import Catalog, SpellError, casting
from .world import TREASURE, World


def _section(n: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": n["id"], "title": n["title"], "pages": [n["page_start"], n["page_end"]],
        "summary": n["summary"] or "(not digested yet)",
    }


# A stat block's labelled lines and its sections, in the order the books print them.
STAT_BLOCK_LINES = (
    ("saving_throws", "Saving Throws"), ("skills", "Skills"),
    ("damage_vulnerabilities", "Damage Vulnerabilities"), ("damage_resistances", "Damage Resistances"),
    ("damage_immunities", "Damage Immunities"), ("condition_immunities", "Condition Immunities"),
    ("senses", "Senses"), ("languages", "Languages"),
)
STAT_BLOCK_SECTIONS = (
    ("traits", "Traits", None), ("actions", "Actions", None), ("bonus_actions", "Bonus Actions", None),
    ("reactions", "Reactions", None), ("legendary_actions", "Legendary Actions", "legendary_intro"),
    ("lair_actions", "Lair Actions", "lair_intro"), ("other", "More", None),
)


def format_stat_block(name: str, sb: dict[str, Any]) -> str:
    """A stat block as text: what the stat_block tool returns, and what a ```statblock fence holds
    for the app to show as a card (markdown.js reads it back)."""
    def mod(score: int) -> str:
        return f"{score} ({(score - 10) // 2:+d})"

    abilities = [(a[:3].upper(), sb.get(a)) for a in
                 ("strength", "dexterity", "constitution", "intelligence", "wisdom", "charisma")]
    top = [f"AC {sb['armor_class']}", sb.get("initiative") and f"Initiative {sb['initiative']}",
           f"HP {sb['hit_points']}", f"Speed {sb['speed']}", sb.get("challenge") and f"CR {sb['challenge']}"]
    lines = [name, *([sb["size_type"]] if sb.get("size_type") else []), " · ".join(t for t in top if t)]
    if any(v is not None for _, v in abilities):
        lines.append("  ".join(f"{a} {mod(v) if v is not None else '—'}" for a, v in abilities))
    lines += [f"{label} {sb[field]}" for field, label in STAT_BLOCK_LINES if sb.get(field)]
    for field, title, intro in STAT_BLOCK_SECTIONS:
        items = sb.get(field) or []
        if items or (intro and sb.get(intro)):
            lines += ["", f"{title}:", *([sb[intro]] if intro and sb.get(intro) else []), *(f"- {i}" for i in items)]
    return "\n".join(lines)


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1)


PAGE = 60  # entities per find_entities page
SHOWN = 50  # most of a list a result spells out; past it, how many more
# Most of an entity a lookup shows; what's past these is counted, not shown.
CAPS = {"aliases": 12, "facts": 40, "past": 15, "possible": 15}


def _capped(view: dict[str, Any]) -> dict[str, Any]:
    """An entity's view cut to a size that fits in a conversation."""
    out = dict(view)
    for k, n in CAPS.items():
        if len(out.get(k) or []) > n:
            out[f"{k}_not_shown"] = len(out[k]) - n
            out[k] = out[k][:n]
    return out


def _clip(text: str, most: int = 200) -> str:
    return text if len(text) <= most else text[:most - 3] + "…"


def _brief_entity(r: dict[str, Any]) -> dict[str, Any]:
    aliases = r["aliases"]
    out = {
        "id": r["id"], "kind": r["kind"], "name": r["name"],
        "aliases": "; ".join(aliases[:5]) + (f" (+{len(aliases) - 5} more)" if len(aliases) > 5 else ""),
        "current": r["current"],
        "about": _clip(r["description"] or ""),
    }
    if (latest := r["latest"]) and latest["text"] != r["description"]:
        out["latest"] = f"session {latest['session']}: {_clip(latest['text'])}"
    return out


def _brief_holding(h: dict[str, Any]) -> dict[str, Any]:
    """One of the party's items, for a conversation: only what's set."""
    out: dict[str, Any] = {"id": h["id"], "name": h["name"]}
    if h["qty"] != 1:
        out["qty"] = h["qty"]
    for k in ("notes", "value_gp", "bonuses", "requires_attunement", "equipped", "attuned"):
        if h[k]:
            out[k] = h[k]
    if h["item"] and h["item"]["name"]:
        out["world_item"] = h["item"]["name"]  # what it is in the world; its definition, if any, is in bonuses etc.
    if h["item"] and h["item"].get("secret"):
        out["definition_secret"] = True  # the party doesn't know what it does
    return out


def _page(items: list[Any], offset: int, name: str) -> dict[str, Any]:
    offset = max(offset, 0)
    out: dict[str, Any] = {"total": len(items), name: items[offset:offset + PAGE]}
    if offset + PAGE < len(items):
        out["next_offset"] = offset + PAGE
    return out


@dataclass
class ToolContext:
    store: Store
    campaign: Campaign
    session: int | None = None  # the session being ingested; otherwise the latest one
    run_kind: str = "chat"
    run_id: int | None = None
    user_id: int | None = None  # who's asking, when signed in: owns the characters and encounters they make
    conversation_id: int | None = None  # the chat this is, if it's one: where an encounter was made

    @property
    def world(self) -> World:
        return World(self.store, self.campaign)

    @property
    def clock(self) -> int:
        """The session that writes are dated to."""
        return self.session if self.session is not None else self.store.current_session(self.campaign)

    def run(self) -> int:
        """This conversation's or ingest's run, started on its first write."""
        if self.run_id is None:
            self.run_id = self.world.start_run(self.run_kind, session=self.clock)
        return self.run_id


def build_tools(ctx: ToolContext, writable: bool = True) -> list[Callable[..., str]]:
    store, campaign, world = ctx.store, ctx.campaign, ctx.world

    # -- reference material --------------------------------------------------

    def list_sources() -> str:
        """List the reference documents loaded for this campaign (modules, notes, transcripts) with their page ranges."""
        return _json(store.sources(campaign))

    def search_reference(query: str, source: str | None = None, limit: int = 8) -> str:
        """Full-text search over the campaign's reference material. Returns chunk ids, pages, headings and snippets.

        Use specific terms: creature or NPC names, place names, item names,
        distinctive phrases. Search several phrasings if the first finds
        nothing. Snippets are partial: call read_reference on a hit before
        quoting stats, DCs or rewards.

        Args:
            query: Words to search for, e.g. "Strahd von Zarovich lair actions".
            source: Restrict to one source title from list_sources.
            limit: Maximum hits to return.
        """
        hits = store.search(campaign, query, limit=limit, source=source)
        return _json(hits) if hits else "No matches. Try other names or fewer words."

    def read_reference(chunk_id: int, before: int = 0, after: int = 1) -> str:
        """Read the full text of a reference chunk, plus neighbouring chunks. Stat blocks and room descriptions often continue into the next chunk.

        Args:
            chunk_id: Chunk id from search_reference.
            before: How many preceding chunks to include.
            after: How many following chunks to include.
        """
        rows = store.read_chunks(campaign, chunk_id, before=before, after=after)
        return _json(rows) if rows else f"No chunk {chunk_id}."

    def read_pages(source: str, first_page: int, last_page: int) -> str:
        """Read whole pages of a PDF source, e.g. to see an entire encounter or appendix entry.

        Args:
            source: Source title from list_sources.
            first_page: First page number (as printed in search results).
            last_page: Last page number, inclusive. Keep ranges to a few pages.
        """
        rows = store.read_pages(campaign, source, first_page, min(last_page, first_page + 5))
        return _json(rows) if rows else "Nothing on those pages."

    def _visible(source_id: int) -> bool:
        return any(src["id"] == source_id for src in store.sources(campaign)) and not (
            campaign.spoiler_safe and store.source(source_id)["dm_only"]
        )

    def outline(section_id: int | None = None, source: str | None = None) -> str:
        """Browse the digested outline of the reference material: section summaries with page ranges.

        With no arguments: each book's summary and its top-level sections.
        With section_id: that section's summary and its subsections. A
        section without subsections gives its pages; read them with
        read_pages for exact text.

        Args:
            section_id: A section id from an earlier outline result.
            source: Show one source's top level (title from list_sources).
        """
        if section_id is None:
            books = [o for o in store.source_overviews(campaign) if source in (None, o["source"])]
            if not books:
                return "Nothing has been digested yet; use search_reference instead."
            return _json([
                {"source": b["source"], "summary": b["summary"],
                 "sections": [_section(s) for s in b["sections"]]}
                for b in books
            ])
        source_id = store.digest_node_source(section_id)
        if source_id is None or not _visible(source_id):
            return f"No section {section_id}."
        nodes = store.digest_outline(source_id)
        node = next(n for n in nodes if n["id"] == section_id)
        out = _section(node) | {"source": store.source(source_id)["title"]}
        out["subsections"] = [_section(n) for n in nodes if n["parent_id"] == section_id]
        return _json(out)

    # -- campaign state ------------------------------------------------------

    def find_entities(
        kind: str | None = None, query: str | None = None, in_play_only: bool = False, offset: int = 0,
    ) -> str:
        """List people, places and things in the campaign with their current status and location.

        Call with no arguments for an overview: how many of each kind there
        are, and what the table has interacted with. Check here before
        recording facts about something new, so you add to the existing
        entity rather than creating a duplicate under a slightly different name.

        Args:
            kind: npc, pc, monster, location, item, quest, faction or lore.
            query: Part of a name, alias or anything said about it.
            in_play_only: Only things the table has interacted with, not everything from the book.
            offset: Skip this many, to page through a long list.
        """
        overview = kind is None and query is None and not in_play_only
        rows = world.list(kind=kind, q=query, in_play=in_play_only or overview)
        if overview:  # the party, whether or not anything has happened to them yet
            rows = world.list(kind="pc") + [r for r in rows if r["kind"] != "pc"]
            counts: dict[str, int] = {}
            for r in world.list():
                counts[r["kind"]] = counts.get(r["kind"], 0) + 1
            if not counts:
                return "Nothing in this campaign's world yet."
            head = {"counts_by_kind": counts, "note": "Pass a kind or a query to list the rest."}
            return _json(head | _page([_brief_entity(r) for r in rows], offset, "in_play"))
        if not rows:
            return "Nothing matches."
        return _json(_page([_brief_entity(r) for r in rows], offset, "entities"))

    def lookup(name: str, as_of_session: int | None = None) -> str:
        """Everything known about a person, creature, place, item or quest: true now, true before, and possible.

        Matches names and aliases ("the hag", "the burgomaster"), then partial
        names, then what's been said about things; "#1234" is the entity with
        that id (find_entities and lookup show ids). A name several things
        have gives each of them. Each fact shows the
        sessions it held for (0 = before play, e.g. "3-7" or "5-" for still
        true) and its source (a book page, a session, chat). Book material is
        the starting state; facts from play supersede it.

        Args:
            name: A name, title or description, e.g. "Morgantha" or "the windmill hag".
            as_of_session: See the world as it was at the end of this session instead of now.
        """
        hits = world.lookup(name, as_of=as_of_session)
        return _json([_capped(h) for h in hits]) if hits else "No match. Try find_entities or search_reference."

    def hidden_facts(entity: str) -> str:
        """The facts about an entity the party doesn't know (yet), to mark the ones they've learned
        with party_learned. In a player's campaign each gives only its fact_id and whether it's from
        the reference material or from play, so nothing is spoiled.

        Args:
            entity: The entity, by its name or an alias, or "#id".
        """
        e = _entity(entity)
        if isinstance(e, str):
            return e
        facts = world.hidden_facts(e["id"])
        if not facts:
            return f"The party knows everything recorded about {e['name']}."
        if campaign.spoiler_safe:
            facts = [{"fact_id": f["fact_id"], "source": "play" if f["from_play"] else "the reference material"}
                     for f in facts]
        return _json({"entity": e["name"], "hidden": [
            {k: v for k, v in f.items() if k not in ("party_knows", "from_play")} for f in facts]})

    def stat_block(name: str) -> str:
        """The full stat block of a creature or NPC, as the book prints it, ready to run in combat.

        A creature the book runs on another's stat block ("Aetala (NG veteran)")
        gets that one, titled with both names: "Aetala (Veteran)".

        Args:
            name: Name or alias ("#id" for one by its id), e.g. "Morgantha" or "dread boar".
        """
        e = world.creature(name)
        view = world.view(e["id"]) if e else None
        if view is None:
            hits = world.lookup(name, limit=1)
            view = hits[0] if hits else None
        if view is None:
            return f"No creature called {name!r}. Try find_entities(kind='monster')."
        blocks = world.attribute_values(view["id"], "stat_block")
        if blocks:
            return "\n\n".join(format_stat_block(view["name"], json.loads(b)) for b in blocks)
        if found := world.stat_block(view["id"]):
            sb, source = found
            return format_stat_block(f"{view['name']} ({source['name']})", sb)
        return f"{view['name']} has no stat block in the digested material. Try search_reference."

    def rules(name: str) -> str:
        """The rules for a 5e magic item, spell, weapon, armor or piece of gear, as the SRD 5.1 words them.

        Takes the name the way the table says it: "Potion of Healing", "Scroll of
        Sending" (the spell, and the scroll's save DC and attack bonus), "+1
        Arrows", "Ring of Resistance (Fire)", "a fine dagger". Falls back to a
        search of the rules text ("fire resistance"). The book a campaign is built
        on can change a thing, so where it says otherwise, the book wins. For
        what a spell is in this campaign (its own spells, and its wording of the
        SRD's), use spells.

        Args:
            name: The thing's name, or words to search the rules for.
        """
        found = srd.about(name) or srd.search(name)
        if not found:
            return f"The SRD has nothing called {name!r}. Try lookup or search_reference for the book's own items."
        return "\n\n".join(f"## {r['name']}\n*{r['subtitle']}*\n" + (f"\n{r['note']}\n" if r.get("note") else "")
                            + f"\n{r['text']}" for r in found) + f"\n\n({srd.LICENSE})"

    catalog = Catalog(store, campaign.id)

    def spells(name: str = "", list_of: str = "", level: int | None = None) -> str:
        """The campaign's spell catalog: the SRD's spells and the campaign's own (other books, homebrew).

        With the name of a spell, what it is and does in full. Otherwise the
        spells whose name (then text) has those words, on a class's list
        ("Wizard") and of a level (0 for cantrips) if given, in brief: for
        choosing spells at a level up, check get_character's spellcasting for
        the highest level and how many.

        Args:
            name: A spell's name, or words to look for.
            list_of: A class whose spell list to look in.
            level: Only spells of this level.
        """
        if name and (entry := catalog.entry(name)) and not list_of and level is None:
            return _json(entry)
        found = catalog.search(name, list_of, level)
        if not found:
            return "No spell like that in the catalog." + (" Add it with define_spell." if writable else "")
        return _json([{k: s[k] for k in ("name", "level", "school", "casting_time", "concentration", "ritual",
                                          "classes", "origin")} for s in found])

    def define_spell(spell: SpellInfo, replacing: str = "") -> str:
        """Add a spell to the campaign's catalog (from another book, or homebrew), or change one: what
        it is and does, as the book words it, and whose class lists have it. Changing an SRD spell gives
        the campaign its own wording of it. Sheets name spells from the catalog.

        Args:
            spell: The spell: name, level (0 for a cantrip), school, casting_time, range, components,
                duration, concentration, ritual, description, classes.
            replacing: The name of the spell this changes, when renaming it.
        """
        try:
            info = catalog.define(spell, ctx.user_id, replacing=replacing or (spell.name if catalog.get(spell.name) else None))
        except SpellError as err:
            return f"Not done: {err}"
        return f"{info.name} is in the catalog ({catalog.origin(info.name)})."

    def encounter(title: str, creatures: list[encounters.Creature], party_size: int | None = None,
                  party_level: int | None = None) -> str:
        """Put a fight together: every creature's stat block, its XP, and how hard it is for the party.

        One call for a whole fight, rather than a stat_block call per
        creature. Give each kind of creature once with how many; where the
        adventure changes one ("use the violet fungus stat block with 45 HP
        (10d8) and vulnerability to fire"), pass its hp and a note. The party
        defaults to the campaign's characters (how many, average level); with
        no characters, pass the size and level the user gave. Never assume a
        level: without one there's no difficulty, so ask for it.

        The fight is saved in the campaign's Encounters, where the user can
        run it: turn order, hit points, conditions, legendary actions. Call
        it once per fight you mean to show; a variant ("make it harder") is
        a fight of its own.

        Returns JSON: each creature's AC, HP, CR and XP (found false if no
        stat block is in the material: say so, never invent one), the total
        and adjusted XP and the difficulty by the DMG's rules, and `show`: a
        ```encounter block to put in your answer as it is. The app renders it
        as a card with every stat block and a button to run the fight, so
        don't reprint the stat blocks yourself.

        Args:
            title: A short name for the fight, as a DM would file it: "Boar hunt at the cave", "Gaius and Argyn on Yonder".
            creatures: Each kind of creature: name (as the book gives it), count, and optionally hp and note.
            party_size: How many characters, only if the user gave a party other than the campaign's.
            party_level: Their level, likewise; leave both out to use the campaign's party, which then
                follows it as it grows and levels.
        """
        default = encounters.party_of(store, campaign)
        size = party_size or (default.size if default else None)
        level = party_level or (default.level if default else None)
        # Difficulty only for a party whose size and level are both known: a guessed level makes a
        # confident "deadly" out of nothing. The fight keeps a party only when one was given; with
        # none it's scored against the campaign's party as it is whenever it's looked at.
        party = encounters.Party(size=size, level=level) if size and level else None
        given = party if (party_size or party_level) else None
        spec = encounters.Spec(creatures=creatures, party=given)
        result = encounters.build(store, campaign, spec)  # as it's saved: with no party given, the campaign's
        for c, found in zip(spec.creatures, result["creatures"]):
            c.id = found["id"]  # the card shows what was matched here, whatever names change later
        encounter_id = store.create_encounter(
            campaign, ctx.user_id, ctx.conversation_id, title or "Encounter",
            spec.model_dump(exclude_none=True, exclude_defaults=True))
        show = "```encounter\n" + json.dumps({"id": encounter_id}) + "\n```"
        out = encounters.summary(result) | {"show": show}
        if party is None:
            out["no_difficulty"] = ("The party's " + ("level" if size else "size and level")
                                    + " aren't known, so there's no difficulty: ask for them rather than assume.")
        return _json(out)

    def treasure(place: str) -> str:
        """What the book puts at a place or on a creature (coins, items, magic), still there unless taken.

        When the party takes some, end that fact (end_fact) and add it to the
        party's inventory (add_items), held by the party or whoever took it.

        Args:
            place: A location, keyed area ("C3"), creature or NPC, by name or alias.
        """
        e = _entity(place)
        if isinstance(e, str) and not e.startswith("No entity"):
            return e
        view = world.view(e["id"]) if not isinstance(e, str) else None
        if view is None:
            return f"Nothing called {place!r}. Try find_entities(kind='location')."
        found = [f for f in view["facts"] if f["statement"].startswith(TREASURE)]
        taken = [f for f in view["past"] if f["statement"].startswith(TREASURE)]
        if not found and not taken:
            return f"The book lists no treasure at {view['name']}."
        return _json({"name": view["name"], "treasure": found, "already_taken": taken})

    def roll_table(name: str, roll: int | None = None) -> str:
        """Roll on one of the book's tables (random encounters, treasure, rumors), or list them.

        Args:
            name: Part of the table's name, e.g. "random encounters" or "trinkets". Empty to list every table.
            roll: Use this roll instead of rolling, e.g. one the player made at the table.
        """
        every = store.roll_tables(campaign)
        q = name.strip().lower()
        hits = [t for t in every if q in t["name"].lower()] if q else every
        if not q or len(hits) != 1:
            exact = [t for t in hits if t["name"].lower() == q]
            if len(exact) == 1:
                hits = exact
            else:
                listed = [{"name": t["name"], "dice": t["dice"], "source": t["source"], "pages": t["pages"]} for t in hits]
                return _json({"tables": listed[:PAGE]}) if hits else "No such table. Call with an empty name to list them."
        t = hits[0]
        try:
            n = roll if roll is not None else tables.roll(t["dice"])
        except ValueError:
            return _json({"table": t, "note": f"Can't roll {t['dice']!r} automatically; pick a row."})
        row = tables.row_for(t, n)
        return _json({"table": t["name"], "source": t["source"], "pages": t["pages"], "dice": t["dice"], "roll": n,
                      "result": row["result"] if row else None,
                      **({} if row else {"note": "No row matches that roll.", "rows": t["rows"]})})

    def timeline(name: str) -> str:
        """How one entity changed session by session: facts beginning and ending, and the events it was in.

        Args:
            name: Name or alias, or "#id".
        """
        e = _entity(name)
        if isinstance(e, str):
            return e
        if world.view(e["id"]) is None:
            return f"No entity called {name!r}."
        return _json({"id": e["id"], "name": e["name"], "timeline": world.timeline(e["id"])})

    def check_consistency() -> str:
        """Find what in the campaign's record contradicts itself, to fix: changes nothing. Reports
        - several_current: an attribute (status, location, holder...: each holds one value at a time)
          with more than one current value on one entity: end_fact or retract_fact all but the right one;
        - bad_dates: facts that end before they begin, or are dated to a session that doesn't exist;
        - inventory_holder: something in the party's inventory whose world item says someone else holds
          it (its current `holder` fact): give_item, or record_fact the right holder;
        - quests_with_the_dead: quests still active that name someone or something now dead or destroyed.
        Each gives the fact and entity ids to fix it with. Run it after deleting, moving or merging
        sessions and entities. In a player's campaign it checks only what the party knows.
        """
        found = world.consistency()
        problems = {k: v for k, v in found.items() if v}
        if not problems:
            return "Nothing contradicts itself."
        out: dict[str, Any] = {"problems": {k: len(v) for k, v in problems.items()}}
        for k, v in problems.items():
            out[k] = v[:SHOWN]
            if len(v) > SHOWN:
                out[f"{k}_not_shown"] = len(v) - SHOWN
        return _json(out)

    def list_sessions() -> str:
        """List the sessions, oldest first, with their recaps. A session of kind "recap" stands for a
        stretch of play written up afterwards (about `covers` sessions of it), not one evening."""
        return _json(store.sessions(campaign))

    def _when(session: int | None) -> int | str:
        """The session a write is dated to: the given one (an existing session, for writing up the
        past), else the latest. A string says why it can't be."""
        if session is None:
            return ctx.clock
        if session == ctx.clock or any(s["number"] == session for s in store.sessions(campaign)):
            return session
        return f"There's no session {session}; list_sessions shows them, and add_recap adds one for past play."

    def add_recap(title: str, summary: str, covers: int | None = None, played: str = "",
                  before: int | None = None) -> str:
        """Write up a stretch of past play that has no transcript (the campaign before the app, or
        sessions nobody recorded) as a recap: a session record on the same timeline as played
        sessions, so what happened in it is dated and found like everything else.

        A recap goes after every session so far, unless `before` puts it where it happened: just
        before that session, which moves it and every later session one number on, with everything
        dated to them (facts, names, journal entries). Then date what happened in the recap to its
        number: record_fact, end_fact, party_learned and add_journal_entry take session. To rewrite
        a recap, use edit_session; to put one in its place afterwards, move_session.

        Args:
            title: A few words, e.g. "Estoria and the Great Labors".
            summary: The recap a player could read: what happened, in order.
            covers: About how many sessions of play it stands for.
            played: When, roughly, e.g. "2024".
            before: The session it came just before, from list_sessions.
        """
        if before is None:
            number = store.next_ingest_session(campaign)
        else:
            if not any(x["number"] == before for x in store.sessions(campaign)):
                return f"There's no session {before}; list_sessions shows them."
            try:
                world.open_session_before(before)
            except ValueError as err:
                return f"Not added: {err}."
            number = before
        store.upsert_session(campaign, number, played_on=played or None, title=title.strip(),
                             summary=summary.strip(), kind="recap", covers=covers)
        out = f"Recap {number}: {title.strip()}" + (f" (about {covers} sessions)" if covers else "") + "."
        return out + (f" Sessions from {before} on are one number later." if before is not None else "")

    def move_session(number: int, before: int | None = None) -> str:
        """Put a session (a recap or a played one) where it belongs in the order of play, with
        everything dated to it: its facts, names and journal entries. The sessions between trade
        numbers, so the moved one, and those it passes, are renumbered; read list_sessions again
        afterwards. Refused if a fact would end before it began.

        Args:
            number: The session to move, from list_sessions.
            before: The session it should come just before; leave out to make it the latest.
        """
        numbers = [x["number"] for x in store.sessions(campaign)]
        for n in (number, before):
            if n is not None and n not in numbers:
                return f"There's no session {n}; list_sessions shows them."
        if before == number:
            return f"Session {number} can't go before itself."
        try:
            moves = world.move_session(number, before)
        except ValueError as err:
            return f"Not moved: {err}."
        if not moves:
            return f"Session {number} is there already."
        return "Moved. Sessions renumbered: " + ", ".join(f"{a} is now {b}" for a, b in sorted(moves.items())) + "."

    def delete_session(number: int, confirm: bool = False) -> str:
        """Delete a session (a played one or a recap) that shouldn't be there: a duplicate, a recap
        written by mistake, an upload of the wrong night. It goes as if it had never been played: its
        recap and uploads, its journal entries, and the facts and names that began in it. What ended
        in it is true again, and what the party learned in it they no longer know. The inventory
        stays as it is. Every later session moves one number down; read list_sessions again afterwards.

        First call it without confirm: that changes nothing and says what would go. Show the user,
        and call again with confirm=true once they agree.

        Args:
            number: The session, from list_sessions.
            confirm: True to delete it; leave out to see what would be deleted.
        """
        session = next((x for x in store.sessions(campaign) if x["number"] == number), None)
        if session is None or number < 1:
            return f"There's no session {number}; list_sessions shows them."
        try:
            r = world.delete_session(number, confirm=confirm)
        except ValueError as err:
            return f"Not deleted: {err}."
        name = f"session {number}" + (f" ({session['title']})" if session["title"] else "")
        parts = [f"{r['facts']} facts", f"{r['events']} journal entries", f"{r['uploads']} uploads"]
        lines = [", ".join(parts) + " dated to it"]
        known = lambda f: f["party_knows_from"] is not None and f["party_knows_from"] <= ctx.clock  # noqa: E731
        # What it ended is true again: a player hears only of what the party knows.
        reopened = [f for f in r["reopened"] if known(f)] if campaign.spoiler_safe else r["reopened"]
        if reopened:
            lines.append(f"{len(reopened)} facts it ended are true again")
        if r["unlearned"]:
            lines.append(f"{len(r['unlearned'])} facts the party learned in it go back to unknown")
        if r["unlearned_names"] and not campaign.spoiler_safe:
            lines.append(f"{len(r['unlearned_names'])} names the party learned in it go back to unknown")
        if r["inventory"]:
            lines.append(f"the inventory stays; its {r['inventory']} inventory changes are logged at session {number - 1}")
        if r["renumbered"]:
            lines.append("sessions renumbered: " + ", ".join(f"{a} is now {b}" for a, b in r["renumbered"].items()))
        detail = _session_changes(reopened, r["unlearned"], r["unlearned_names"])
        if not confirm:
            return (f"Nothing deleted yet. Deleting {name} would remove " + "; ".join(lines)
                    + ". Call again with confirm=true to delete it." + detail)
        return f"Deleted {name}: " + "; ".join(lines) + "." + detail

    def _session_changes(reopened: list[dict[str, Any]], unlearned: list[dict[str, Any]],
                         names: list[dict[str, Any]]) -> str:
        """The facts and names a session's deletion puts back, one per line, to check and fix. A player
        reads what the party learned then by its fact id and entity: they won't know it after."""
        def listed(title: str, rows: list[str]) -> str:
            more = f"\n- and {len(rows) - SHOWN} more" if len(rows) > SHOWN else ""
            return f"\n\n{title}:\n" + "\n".join(f"- {x}" for x in rows[:SHOWN]) + more if rows else ""

        def fact(f: dict[str, Any], text: bool = True) -> str:
            return f"fact {f['fact_id']} about {f['entity']} (#{f['entity_id']})" + (f": {f['statement']}" if text else "")

        return (listed("Facts true again", [fact(f) + (" (current again)" if f["current"] else " (until a later value)")
                                            for f in reopened])
                + listed("The party no longer knows", [fact(f, not campaign.spoiler_safe) for f in unlearned])
                + ("" if campaign.spoiler_safe else listed(
                    "Names the party no longer knows", [f"{n['alias']!r} for {n['entity']} (#{n['entity_id']})" for n in names])))

    def edit_session(number: int, title: str | None = None, summary: str | None = None,
                     covers: int | None = None, played: str | None = None) -> str:
        """Rewrite a session's title or recap (a played session's or a recap's), e.g. to correct it or to
        take out something the players mustn't read. Everyone in the campaign reads these. Only what's
        given changes; read the session first (list_sessions) and send the whole new recap.

        Args:
            number: The session, from list_sessions.
            title: Its new title.
            summary: Its new recap.
            covers: For a recap: about how many sessions of play it stands for.
            played: When it was played, e.g. "2026-11-08" or "2024".
        """
        session = next((x for x in store.sessions(campaign) if x["number"] == number), None)
        if session is None:
            return f"There's no session {number}; list_sessions shows them."
        if covers is not None and session["kind"] != "recap":
            return f"Session {number} was played, not a recap: covers is only for recaps."
        store.upsert_session(campaign, number, played_on=played.strip() if played is not None else None,
                             title=title.strip() if title is not None else None,
                             summary=summary.strip() if summary is not None else None, covers=covers)
        return f"Session {number} rewritten."

    def recent_journal(session: int | None = None, limit: int = 40) -> str:
        """Read the campaign journal: the ordered log of what happened.

        Args:
            session: Only events from this session number.
            limit: Most recent N events.
        """
        rows = world.events(session=session, limit=limit)
        return _json(rows) if rows else "The journal is empty."

    def record_fact(
        entity: str,
        statement: str,
        kind: str | None = None,
        attribute: str | None = None,
        value: str | None = None,
        aliases: list[str] | None = None,
        party_knows: bool = True,
        modality: str = "fact",
        session: int | None = None,
    ) -> str:
        """Record something true about a person, place or thing, from the current session on.

        Write `statement` as a standalone sentence ("Ireena is staying at the
        Blue Water Inn"). For a property that has one value at a time, also
        give `attribute` and `value`: recording a new value ends the old one,
        which stays in the history. Common attributes: status (alive, dead,
        missing, active, completed, failed), location, holder (who has an
        item), disposition (toward the party), leader, allegiance, condition.
        Leave `attribute` out for everything else; use end_fact when such a
        statement stops being true.

        Args:
            entity: Name or alias of the entity, or "#id". Created if new, in which case `kind` is required.
            statement: The fact as a sentence.
            kind: npc, pc, monster, location, item, quest, faction or lore. Needed only for new entities.
            attribute: Single-valued property this sets, if any.
            value: Short value for the attribute, e.g. "dead" or "Vallaki".
            aliases: Other names this entity goes by. The party knows them exactly when it knows this fact:
                a name that gives a secret away goes with a fact the party doesn't know, or in set_alias.
            party_knows: False if this is true but the party hasn't learned it (and the aliases with it).
            modality: "fact", or "rumor" for unconfirmed claims, or "possible" for plans and threats that haven't happened.
            session: When it became true, if earlier than the latest session (a recap's number, writing up the past).
        """
        e = _entity(entity, kind)
        if isinstance(e, str):
            if not e.startswith("No entity"):
                return e
            if not kind or entity.strip().startswith("#"):
                return f"No entity called {entity!r}. Check find_entities, or pass kind to create it."
            e = world.ensure_entity(entity, kind)
        if modality not in ("fact", "rumor", "possible"):
            return "modality must be fact, rumor or possible."
        when = _when(session)
        if isinstance(when, str):
            return when
        run = ctx.run()
        for alias in aliases or []:
            world.add_alias(e["id"], alias, run, when if party_knows else None)
        r = world.record(e["id"], statement, run, when, attribute=attribute, value=value,
                         modality=modality, party_knows=party_knows)
        ended = f"; ended the previous {attribute}" if r["ended"] else ""
        return f"Recorded fact {r['id']} about {e['name']} as of session {when}{ended}."

    def end_fact(fact_id: int, session: int | None = None) -> str:
        """Mark a fact as no longer true as of the current session. It stays in the history.

        Args:
            fact_id: The fact_id shown by lookup.
            session: When it stopped being true, if earlier than the latest session (a recap's number).
        """
        when = _when(session)
        if isinstance(when, str):
            return when
        ok = world.end_fact(fact_id, ctx.run(), when)
        return f"Ended fact {fact_id} at session {when}." if ok else f"No open fact {fact_id}."

    def retract_fact(fact_id: int) -> str:
        """Delete a fact that was recorded by mistake (it never was true), as if it had never been
        recorded; a value it replaced is current again. For something that was true and stopped
        being true, use end_fact instead. Any fact about play (from a session, a recap, chat);
        what the reference material says can't be deleted, only kept from the party
        (keep_from_party) or ended.

        Args:
            fact_id: The fact_id shown by lookup.
        """
        if world.retract_fact(fact_id):
            return f"Deleted fact {fact_id}."
        return (f"No fact {fact_id} about play. The reference material's facts can't be deleted:"
                " keep_from_party hides one from the players, end_fact ends it.")

    def edit_fact(fact_id: int, statement: str | None = None, value: str | None = None) -> str:
        """Reword a fact about play, or correct its attribute's value, keeping when it was true. For a
        wrong name, number or spelling, or wording that says more than the party should read.

        Args:
            fact_id: The fact_id shown by lookup.
            statement: The fact as it should read.
            value: The attribute's correct value, if it has an attribute.
        """
        if world.edit_fact(fact_id, statement, value):
            return f"Fact {fact_id} rewritten."
        return f"No fact {fact_id} about play (the reference material's facts can't be reworded)."

    def keep_from_party(fact_id: int) -> str:
        """Hide a fact from the players: the party doesn't know it (yet), though it was recorded as
        known. Any fact, the reference material's too. party_learned undoes it when they find out.

        Args:
            fact_id: The fact_id shown by lookup.
        """
        if world.keep_from_party(fact_id):
            return f"Fact {fact_id} is kept from the party."
        return f"No fact {fact_id} the party knows."

    def delete_journal_entry(event_id: int) -> str:
        """Delete a journal entry that was recorded by mistake (it didn't happen), from any session.

        Args:
            event_id: The entry's id, from recent_journal.
        """
        if world.delete_event(event_id):
            return f"Deleted journal entry {event_id}."
        return f"No journal entry {event_id}."

    def edit_journal_entry(event_id: int, text: str | None = None, entities: list[str] | None = None) -> str:
        """Reword a journal entry, from any session: to correct it, or to take out what the players
        mustn't read (everyone in the campaign reads the journal). Or change who it says was involved.
        move_journal_entry changes where it is.

        Args:
            event_id: The entry's id, from recent_journal.
            text: The entry as it should read.
            entities: Everyone involved, by name or alias (replacing those it names now).
        """
        if text is not None and not text.strip():
            return "An entry needs text; delete_journal_entry removes one."
        ids = None
        if entities is not None:
            found = _resolve_all(entities)
            if isinstance(found, str):
                return found
            ids = found
        if world.edit_event(event_id, text, ids):
            return f"Journal entry {event_id} rewritten."
        return f"No journal entry {event_id}."

    def move_journal_entry(event_id: int, before: int | None = None, session: int | None = None) -> str:
        """Put a journal entry where it happened: just before another entry (in that one's session),
        or at the end of a session. For entries written up out of order, or dated to the wrong session.

        Args:
            event_id: The entry to move, from recent_journal.
            before: The entry it happened just before.
            session: The session it happened in, when it goes after everything there (without `before`).
        """
        if world.event(event_id) is None:
            return f"No journal entry {event_id}."
        where = _entry_place(before, session)
        if isinstance(where, str):
            return where
        when, before = where
        if before == event_id:
            return "An entry can't go before itself."
        world.move_event(event_id, when, before)
        return f"Journal entry {event_id} is now in session {when}" + (
            f", just before entry {before}." if before is not None else ", after everything else in it.")

    def _resolve_all(names: list[str]) -> list[int] | str:
        """Entities by name or alias, or a message naming the ones that aren't anyone."""
        found = {n: _entity(n) for n in names}
        if ambiguous := [e for e in found.values() if isinstance(e, str) and not e.startswith("No entity")]:
            return ambiguous[0]
        if missing := [n for n, e in found.items() if isinstance(e, str)]:
            return f"No entity called {', '.join(map(repr, missing))}. Check find_entities, or record_fact to add one."
        return [e["id"] for e in found.values()]

    def _entry_place(before: int | None, session: int | None) -> tuple[int, int | None] | str:
        """Where a journal entry goes, as (session, before): before an entry, in its session; or at the
        end of a session (the latest, without either). A string says why it can't go there."""
        if before is None:
            when = _when(session)
            return when if isinstance(when, str) else (when, None)
        at = world.event(before)
        if at is None:
            return f"No journal entry {before}."
        if session is not None and session != at["session"]:
            return f"Entry {before} is in session {at['session']}, not {session}; leave session out to go before it."
        return at["session"], before

    # -- names ---------------------------------------------------------------

    def _entity(name: str, kind: str | None = None, alias: str | None = None) -> dict[str, Any] | str:
        """The entity `name` means ("#1234" by its id), or a message: that there's none, or, when the
        name is several things', which (to call again with "#id"). With `alias`, only those that
        go by that name count."""
        e, candidates = world.pick(name, kind)
        if e is None and alias is not None and candidates:
            having = [c for c in candidates if alias.strip().lower() in
                      (a.lower() for a in (world.entity(c["id"]) or {}).get("aliases", []))]
            if len(having) == 1:
                return world.entity(having[0]["id"])
            candidates = having or candidates
        if e is not None:
            return e
        if candidates:
            return (f"{name!r} could be any of these; say which with its id, as \"#{candidates[0]['id']}\":\n"
                    + _json(candidates))
        return f"No entity called {name!r}. Try find_entities."

    def set_alias(entity: str, alias: str, party_knows: bool = True, session: int | None = None) -> str:
        """Give an entity another name it goes by, or change whether the party knows it by that name.

        Players see every alias the party knows beside the entity's name, so a
        name that gives a secret away (a disguise's true name, "the windmill
        hag" for the kindly baker) needs party_knows false until they find out;
        then set it again with party_knows true.

        Args:
            entity: The entity, by its name or an alias, or "#id" (from find_entities or lookup).
            alias: The other name.
            party_knows: Whether the party knows it by this name.
            session: When they learned it, if earlier than the latest session.
        """
        e = _entity(entity)
        if isinstance(e, str):
            return e
        if alias.strip().lower() == e["name"].lower():
            return f"{alias!r} is {e['name']}'s own name, not an alias; rename_entity changes that."
        when = _when(session)
        if isinstance(when, str):
            return when
        known = when if party_knows else None
        if not world.alias_known(e["id"], alias, known):
            world.add_alias(e["id"], alias, ctx.run(), known)
        return f"{e['name']} goes by {alias.strip()!r}" + (
            f", known to the party from session {known}." if known is not None else "; the party doesn't know it.")

    def remove_alias(entity: str, alias: str) -> str:
        """Take a name away from an entity: it never went by it, or it's a name players mustn't see and
        the DM doesn't need (set_alias with party_knows false hides one instead).

        Args:
            entity: The entity, by its name or another alias, or "#id".
            alias: The name to remove.
        """
        e = _entity(entity, alias=alias)
        if isinstance(e, str):
            return e
        if world.remove_alias(e["id"], alias):
            return f"{e['name']} no longer goes by {alias.strip()!r}."
        return f"{e['name']} has no alias {alias!r}; its aliases are: {'; '.join(e['aliases']) or 'none'}."

    def rename_entity(entity: str, name: str, keep_old_name: bool = False) -> str:
        """Change an entity's own name: misspelled, or the wrong one. Players see the name of anything
        the party knows about, so a secret identity is never an entity's name: give the persona its
        own entity under the name the party knows.

        Args:
            entity: The entity, by its name or an alias, or "#id" (from find_entities or lookup).
            name: Its name as it should be.
            keep_old_name: Keep the old name as an alias the party knows (when it's still a name it goes by).
        """
        e = _entity(entity)
        if isinstance(e, str):
            return e
        if (linked := store.character_for_entity(e["id"])) is not None:
            try:
                store.update_character_details(linked["id"], name=name, reason=f"renamed from {e['name']}")
            except ValueError as err:
                return str(err)
            if not keep_old_name:
                world.remove_alias(e["id"], e["name"])
            return f"Renamed {e['name']} to {name.strip()}, sheet and all."
        try:
            world.rename(e["id"], name)
        except ValueError as err:
            return f"Not renamed: {err}."
        if keep_old_name:
            world.add_alias(e["id"], e["name"], ctx.run(), ctx.clock)
        return f"Renamed {e['name']} to {name.strip()}."

    def delete_entity(entity: str) -> str:
        """Delete an entity that shouldn't exist (a duplicate, a misheard name, one made to hold a
        secret wrongly), with everything recorded about it. Journal entries stay, without it. Not for
        something the reference material describes, a character, or what's in the party's inventory;
        for a duplicate with its own history, merge_entities keeps both.

        Args:
            entity: The entity, by its name or an alias, or "#id" (from find_entities or lookup).
        """
        e = _entity(entity)
        if isinstance(e, str):
            return e
        if why := world.deletable(e["id"]):
            return f"{e['name']} can't be deleted: {why}."
        world.delete_entity(e["id"])
        return f"Deleted {e['name']}."

    def merge_entities(keep: str, merge: str, confirm: bool = False) -> str:
        """Fold a duplicate into the entity it really is: two entries for one person, place or thing
        (a misheard name, an epithet the book lists apart, a creature and the lore about it). Everything
        about `merge` moves to `keep`: its facts (the reference material's too, which stay there when
        the book is digested again), names, journal entries, character sheet and inventory, and its
        name becomes an alias, known to the party since they first knew of it. Where both have a
        current value for the same attribute, the newer stays current. Then `merge` is gone.

        Never merge a persona into who it really is while that's a secret: players see the alias.
        First call it without confirm: that changes nothing and says what would move. Show the
        user, and call again with confirm=true once they agree.

        Args:
            keep: The entity that stays, by its name or an alias, or "#id" (from find_entities or lookup).
            merge: The duplicate, by its name or an alias, or "#id" (from find_entities or lookup).
            confirm: True to merge; leave out to see what would move.
        """
        k, m = _entity(keep), _entity(merge)
        if isinstance(k, str):
            return k
        if isinstance(m, str):
            return m
        if k["id"] == m["id"]:
            return f"{keep!r} and {merge!r} are both {k['name']} already."
        try:
            p = world.merge_preview(k["id"], m["id"])
        except ValueError as err:
            return f"Not merged: {err}."
        if confirm:
            world.merge(k["id"], m["id"])
        book = [f"{p['book_facts']} from the reference material"] if p["book_facts"] else []
        if campaign.spoiler_safe:  # a player hears of what the party knows, and nothing of the rest, not even how much
            moves = [f"the {p['facts']} facts the party knows" + (f" ({book[0]})" if book else "")]
        else:
            book += [f"{p['hidden_facts']} the party doesn't know"] if p["hidden_facts"] else []
            moves = [f"{p['facts']} facts" + (f" ({', '.join(book)})" if book else "")]
        moves.append(f"{p['journal_entries']} journal entries")
        if known := [a for a in p["aliases"] if a not in p.get("secret_aliases", [])]:
            moves.append("its names " + ", ".join(map(repr, known)))
        if p.get("secret_aliases"):
            moves.append("among them names the party doesn't know: " + ", ".join(map(repr, p["secret_aliases"])))
        if p["inventory"]:
            moves.append(f"{p['inventory']} inventory entries")
        if p["character"]:
            moves.append("its character sheet")
        if campaign.spoiler_safe:
            moves.append("and anything the party hasn't learned about it")
        then = f"{m['name']!r} becomes an alias of {k['name']}" + (
            "" if p["name_known_from"] is not None else " that the party doesn't know (they haven't heard of it)")
        if p["clashes"]:
            then += "; both have a current " + ", ".join(p["clashes"]) + ", and the newer value stays current"
        if not confirm:
            return (f"Nothing merged yet. Merging {m['name']} into {k['name']} would move " + ", ".join(moves)
                    + f"; {then}. Call again with confirm=true to merge.")
        return f"Merged {m['name']} into {k['name']}: moved " + ", ".join(moves) + f"; {then}."

    def move_fact(fact_id: int, to: str) -> str:
        """Put a fact on the entity it's really about, when it was recorded on the wrong one (or one
        entry's facts belong to two things). Any fact, the reference material's too: it stays where
        it's put when the book is digested again. Its dates, source and whether the party knows it
        stay as they are. To fold a whole duplicate in, use merge_entities.

        Args:
            fact_id: The fact_id shown by lookup (or hidden_facts).
            to: The entity it's about, by its name or an alias, or "#id" (from find_entities or lookup).
        """
        e = _entity(to)
        if isinstance(e, str):
            return e
        if not world.move_fact(fact_id, e["id"], ctx.run()):
            return f"No fact {fact_id}."
        return f"Fact {fact_id} is now about {e['name']}."

    def party_learned(fact_id: int, session: int | None = None) -> str:
        """Note that the party has now learned an existing fact (for example a secret from the book).

        Args:
            fact_id: The fact_id shown by lookup.
            session: When they learned it, if earlier than the latest session (a recap's number).
        """
        when = _when(session)
        if isinstance(when, str):
            return when
        ok = world.party_learned(fact_id, when)
        return f"The party knows fact {fact_id} as of session {when}." if ok else "Nothing to change."

    def add_journal_entry(text: str, entities: list[str] | None = None, session: int | None = None,
                          before: int | None = None) -> str:
        """Log an event in the journal, e.g. "The party killed Morgantha and freed the children."

        One entry per meaningful event, in the order they happened: each goes after the last
        entry of its session, unless `before` puts it just before an entry already there (for
        something written up later). Record the resulting changes (Morgantha's status, the
        children's location) with record_fact as well.

        Args:
            text: What happened, in past tense, naming who was involved.
            entities: Names or aliases (or "#id"s) of the entities involved.
            session: When it happened, if earlier than the latest session (a recap's number).
            before: The id of the entry (from recent_journal) it happened just before; it goes in that entry's session.
        """
        found = [_entity(n) for n in entities or []]
        if ambiguous := [e for e in found if isinstance(e, str) and not e.startswith("No entity")]:
            return ambiguous[0]
        ids = [e["id"] for e in found if not isinstance(e, str)]  # who isn't in the world yet goes unnamed
        where = _entry_place(before, session)
        if isinstance(where, str):
            return where
        when, before = where
        event_id = world.add_event(text, when, ctx.run(), ids, before=before)
        return f"Logged event {event_id} in session {when}" + (f", just before entry {before}." if before is not None else ".")

    # -- characters ----------------------------------------------------------

    def _find_character(name: str) -> dict[str, Any] | None:
        # This campaign's character by its sheet's name, or by any name its world entity answers to.
        if found := store.find_character(name, campaign):
            return found
        if (e := world.resolve(name, "pc")) and (linked := store.character_for_entity(e["id"])):
            return store.character(linked["id"])
        return None

    def get_character(name: str) -> str:
        """Read a player character's sheet, including computed modifiers, saves, skills and spell DC.
        Each spell says its level and how it's cast (what it does: spells); `spellcasting` says, for
        each class that casts, the highest spell level it can learn and how many it knows or prepares.

        Args:
            name: Character name.
        """
        found = _find_character(name)
        if found is None:
            known = [c["name"] for c in store.characters(campaign_ids=[campaign.id])]
            return f"No character {name!r} in this campaign. Known: {', '.join(known) or 'none'}."
        inv = Inventory(store, campaign, ctx.user_id)
        holder = inv.character_holder(found["id"])
        carried = {"carrying": [_brief_holding(h) for h in inv.holdings(holder)], "purse": inv.purse(holder)}
        if found["sheet"] is None:
            return _json({"name": found["name"], "sheet": None,
                          "sheet_kept_elsewhere": found["sheet_url"] or "elsewhere (not in the app)"} | carried)
        source = {"sheet_from": f"D&D Beyond ({found['sheet_url']}), as read {found['synced_at']}"} \
            if found["sheet_source"] == "dndbeyond" else {}
        sheet = inv.sheet(found)
        known = catalog.resolve(sheet)
        spells = [sp.model_dump() | ({"level": i.level, "school": i.school, "casting_time": i.casting_time,
                                      "range": i.range, "duration": i.duration, "concentration": i.concentration,
                                      "ritual": i.ritual} if (i := known[sp.name]) else {})
                  for sp in sheet.spells]
        return _json(source | {"sheet": found["sheet"] | {"spells": spells}, "derived": sheet.derived(),
                               "spellcasting": casting(sheet)} | carried)

    def update_character(name: str, patch: dict[str, Any], reason: str) -> str:
        """Change a character sheet with a JSON merge patch; creates the character if new.

        Objects merge recursively, a null deletes a key, and lists are
        replaced whole, so read the sheet first and send the complete new
        list when changing spells, attacks or resources.
        Examples: {"hp": {"current": 17}}, {"conditions": ["poisoned"]}.
        A spell on the sheet is {name, prepared, source, spends, notes}: the
        name is the campaign's spell (see spells), the rest is theirs. For a
        spell the catalog doesn't have, also give what it is (level, school,
        casting_time, range, components, duration, concentration, ritual,
        description) and it joins the catalog, or define_spell it first.
        What a character carries and their coin aren't on the sheet: they're
        in the party's inventory (add_items, change_item, give_item, sell_item, change_coin).

        Numbers are built from parts and summed when shown, so record the
        parts, never a total: ability scores (not modifiers); each attack's
        ability ("str", "dex", "finesse", "spell" or "none"), proficient,
        magic bonus and damage parts (dice, type, add_ability for the part
        that adds the ability modifier); AC as a formula (base, abilities,
        max_dex); HP as hp.base, the hit-dice total without Constitution.
        Anything else that adds to a number is a bonus {target, amount,
        source}: on the sheet for features and effects (switch one off with
        active: false, e.g. Rage between fights), or on the item that grants
        it (it counts while equipped, and attuned if requires_attunement).
        An amount can be a number or "prof", "level", "level:rogue",
        "half_level:rogue", an ability ("cha"), or a multiple like
        "2*level". Bonuses to "score:cha" raise the score itself;
        "score_set:str" sets it to at least the amount (Gauntlets of Ogre
        Power). Statuses are what's switched on in play (Rage,
        Concentration with the spell as note): a bonus with during:
        "Rage" counts only while Rage is on. Extra damage that only
        applies sometimes (Sneak Attack, "vs undead", Charge) is a damage
        part with situational set to when it applies; it's added when
        rolling, not in the attack's damage (spends names a resource it
        uses up, like a smite's slot). A status's duration is the rounds
        it lasts (Rage 10). Choices made before an attack roll
        are attack_options {name, applies_to, advantage, to_hit, damage,
        note}: Reckless Attack applies_to ["str", "melee"] with advantage
        "advantage" and the note that attacks against you have advantage;
        Great Weapon Master ["heavy", "melee"], to_hit -5, damage 10.
        Dice can scale:
        "(half_level:rogue)d6". The name is the name only; other names
        go in nicknames.

        Args:
            name: Character name.
            patch: Merge patch against the current sheet.
            reason: What happened, e.g. "took 9 damage from the ghoul".
        """
        found = _find_character(name)
        if found and found["sheet"] is None:
            return (f"{found['name']}'s sheet is kept elsewhere ({found['sheet_url'] or 'not in the app'}), so it"
                    " can't be changed here; what they carry is in the party's inventory.")
        if {"inventory", "currency"} & set(patch):
            return ("Rejected: what a character carries and their coin are in the party's inventory;"
                    " use add_items, change_item, give_item, sell_item or change_coin.")
        updated = merge_patch(found["sheet"] if found else {"name": name}, patch)
        try:
            sheet = catalog.take(FullSheet.model_validate(updated), ctx.user_id)
        except ValidationError as err:
            return f"Rejected, sheet would be invalid: {err}"
        except SpellError as err:
            return f"Rejected: {err}"
        if found:
            store.update_character(found["id"], sheet.model_dump(), reason=reason)
        else:
            store.create_character(sheet.model_dump(), campaign_id=campaign.id, owner_id=ctx.user_id, reason=reason)
        return f"Updated {sheet.name}: {reason}"

    def add_party_member(name: str, sheet_url: str = "", mine: bool = False) -> str:
        """Add a player character whose sheet is kept outside the app (D&D Beyond, paper), so the party's
        inventory can track what they carry and the world knows them. Nothing about their sheet is kept.

        Args:
            name: The character's name.
            sheet_url: Where their sheet is, if it's online (a D&D Beyond link).
            mine: Whether it's the character of whoever is asking; otherwise it's the table's to look after.
        """
        if found := _find_character(name):
            return f"{found['name']} is already in the party."
        character_id = store.create_character(None, campaign.id, ctx.user_id if mine else None,
                                              reason="added; sheet kept elsewhere", name=name, sheet_url=sheet_url)
        return f"Added {name} to the party (id {character_id}); their sheet is kept elsewhere."

    def refresh_from_dndbeyond(name: str, link: str = "") -> str:
        """Read a character's sheet from D&D Beyond again (or for the first time, with their link), when
        it's set to Public there. D&D Beyond is then the sheet's source; what they carry stays the party
        inventory's, and the answer says how the two differ (bring items in with add_items).

        Args:
            name: The character.
            link: Their D&D Beyond link, if the app doesn't have it yet.
        """
        found = _find_character(name)
        if found is None:
            return f"No character {name!r} in this campaign; add_party_member first."
        try:
            url = f"https://www.dndbeyond.com/characters/{dndbeyond.character_id(link or found['sheet_url'] or '')}"
            data = dndbeyond.fetch(url)
            file, leftover = dndbeyond.to_file(data)
        except dndbeyond.DndBeyondError as err:
            return f"Not done: {err}"
        kept = catalog.take(file, ctx.user_id)
        store.mirror_character(found["id"], kept.model_dump(), url, json.dumps(data).encode(),
                               "refreshed from D&D Beyond")
        inv = Inventory(store, campaign, ctx.user_id)
        holder = inv.character_holder(found["id"])
        return _json({"refreshed": file.name, "level": file.level, "not_read": leftover,
                      "carrying_differs": dndbeyond.differences(file, inv.holdings(holder), inv.purse(holder))})

    def create_character(sheet: CharacterFile, reason: str = "created") -> str:
        """Add a new player character to this campaign from a complete sheet.

        Use this to enter a character from a paper sheet, a scan, or a
        description: fill in every field the source shows (ability scores,
        not modifiers; proficient saves and skills by their keys, e.g. "wis",
        "sleight of hand"; spell slots and other limited uses as resources).
        The sheet becomes a character in the party, owned by whoever is
        using this tool, and the world model's player character of that name.

        Numbers are built from parts and summed when shown, so record the
        parts, never a total: ability scores (not modifiers); each attack's
        ability ("str", "dex", "finesse", "spell" or "none"), proficient,
        magic bonus and damage parts (dice, type, add_ability for the part
        that adds the ability modifier); AC as a formula (base, abilities,
        max_dex); HP as hp.base, the hit-dice total without Constitution.
        Anything else that adds to a number is a bonus {target, amount,
        source}: on the sheet for features and effects (switch one off with
        active: false, e.g. Rage between fights), or on the item that grants
        it (it counts while equipped, and attuned if requires_attunement).
        An amount can be a number or "prof", "level", "level:rogue",
        "half_level:rogue", an ability ("cha"), or a multiple like
        "2*level". Bonuses to "score:cha" raise the score itself;
        "score_set:str" sets it to at least the amount (Gauntlets of Ogre
        Power). Statuses are what's switched on in play (Rage,
        Concentration with the spell as note): a bonus with during:
        "Rage" counts only while Rage is on. Extra damage that only
        applies sometimes (Sneak Attack, "vs undead", Charge) is a damage
        part with situational set to when it applies; it's added when
        rolling, not in the attack's damage (spends names a resource it
        uses up, like a smite's slot). A status's duration is the rounds
        it lasts (Rage 10). Choices made before an attack roll
        are attack_options {name, applies_to, advantage, to_hit, damage,
        note}: Reckless Attack applies_to ["str", "melee"] with advantage
        "advantage" and the note that attacks against you have advantage;
        Great Weapon Master ["heavy", "melee"], to_hit -5, damage 10.
        Dice can scale:
        "(half_level:rogue)d6". The name is the name only; other names
        go in nicknames. What they carry goes in inventory (an item that
        gives a bonus carries it: the shield's +2 AC) and their coin in
        currency; both go into the party's inventory, held by them. Spells:
        name, level and whether prepared; what a spell is and does joins the
        campaign's catalog if it isn't there yet (the SRD's are).

        Args:
            sheet: The whole character sheet.
            reason: Where it came from, e.g. "entered from a scan of the paper sheet".
        """
        if _find_character(sheet.name):
            return f"{sheet.name} already exists in this campaign; use update_character to change the sheet."
        try:
            kept = catalog.take(sheet, ctx.user_id)
        except SpellError as err:
            return f"Rejected: {err}"
        character_id = store.create_character(kept.model_dump(), campaign_id=campaign.id,
                                              owner_id=ctx.user_id, reason=reason)
        inv = Inventory(store, campaign, ctx.user_id)
        inv.bring_in(inv.character_holder(character_id), sheet.inventory, sheet.currency,
                     reason=f"{sheet.name}'s, {reason}", run_id=ctx.run())
        return _json({"created": character_id, "derived": inv.sheet(store.character(character_id)).derived()})

    # -- the party's inventory --------------------------------------------------------

    inv = Inventory(store, campaign, ctx.user_id)

    def _holder(name: str | None) -> int | None:
        return inv.resolve_holder(name)

    def _attempt(fn: Callable[[], str]) -> str:
        try:
            return fn()
        except InventoryError as err:
            return f"Not done: {err}"

    def inventory() -> str:
        """Everything the party owns, by who has it: the party's own (unclaimed loot, the shared purse),
        each character, and anyone they've left things with. Each item has an id (for change_item and
        give_item), and, if it does something, its definition: bonuses, attunement, worth."""
        out = inv.overview()
        return _json({"worth_gp": out["worth_gp"], "holders": [
            {"holder": h["name"], "kind": h["kind"], "purse": {k: v for k, v in h["purse"].items() if v},
             "items": [_brief_holding(i) for i in h["items"]]} for h in out["holders"]]})

    def add_items(items: list[dict[str, Any]], reason: str, holder: str = "party") -> str:
        """Add things the party now owns: loot, purchases, gifts.

        Loot nobody has claimed goes to the party (the default); something a
        character took for themselves goes to them. An item named exactly as a
        world item is that item; to say an item is a world item under another
        name (the party's "lion-headed shield" is the Shield of Volkan), give
        world_item. Say what an item does with define_item if the world
        doesn't. Plain loot just needs a name, and value_gp if it's worth something.

        Args:
            items: Each {"name", "qty" (default 1), "notes", "value_gp" (each), "world_item" (optional)}.
                Names and notes say what the thing is, never where the name came from.
            reason: Where it came from, e.g. "looted the ghoul nest".
            holder: "party", or who has them: a character, or anyone else by name.
        """
        def run() -> str:
            to = _holder(holder)
            added = []
            for i in items:
                name, qty = str(i.get("name") or ""), int(i.get("qty") or 1)
                item_id = inv.world_item(str(i["world_item"])) if i.get("world_item") else None
                inv.add(name, qty, to, str(i.get("notes") or ""), float(i.get("value_gp") or 0), item_id=item_id,
                        reason=reason)
                added.append(name + (f" ×{qty}" if qty != 1 else ""))
            return f"Added for {inv.holder_name(to)}: {', '.join(added)}."
        return _attempt(run)

    def change_item(item_id: int, reason: str, name: str | None = None, qty: int | None = None,
                    notes: str | None = None, value_gp: float | None = None, equipped: bool | None = None,
                    attuned: bool | None = None) -> str:
        """Change one of the party's items (an id from inventory): rename it, change how many, its notes or
        what one is worth, equip or attune it. qty 0 removes it (used up, lost); a sale is sell_item.

        Args:
            item_id: The item's id from inventory.
            reason: What happened, e.g. "drank one". Why a name or note changed goes here, not in the notes.
            notes: What the item is or does; blank clears them.
        """
        return _attempt(lambda: inv.change(item_id, reason, name=name, qty=qty, notes=notes, value_gp=value_gp,
                                           equipped=equipped, attuned=attuned))

    def give_item(item_id: int, to: str, reason: str = "", qty: int | None = None) -> str:
        """Hand some or all of an item to someone: a character claiming it, one character giving it to
        another, putting it back with the party's things ("party"), or leaving it with an NPC.

        Args:
            item_id: The item's id from inventory.
            to: "party", a character, or anyone else by name (added as an NPC if the world doesn't know them).
            qty: How many; all of them if not given.
        """
        return _attempt(lambda: inv.move(item_id, _holder(to), qty, reason))

    def sell_item(item_id: int, price: dict[str, int], reason: str = "", qty: int | None = None,
                  buyer: str | None = None, to_party: bool = False) -> str:
        """Sell some or all of an item: it leaves the party and the price arrives, as one change. Use this for
        any sale, rather than removing the item and adding coin.

        Args:
            item_id: The item's id from inventory.
            price: What it sold for in all, by coin: {"gp": 500}.
            reason: Anything more about the sale, e.g. "haggled up from 300".
            qty: How many; all of them if not given.
            buyer: Who bought it, by name (added as an NPC if the world doesn't know them); none if unknown.
            to_party: The price goes to the party's purse rather than whoever sold it.
        """
        def run() -> str:
            to = _holder(buyer) if buyer and buyer.strip() else None
            if buyer and buyer.strip() and to is None:
                raise InventoryError("the party can't buy from itself")
            return inv.sell(item_id, price, qty, to, to_party, reason)
        return _attempt(run)

    def change_coin(holder: str, change: dict[str, int], reason: str, to: str | None = None) -> str:
        """Gain or spend coin, or hand it over. A change, not a total: {"gp": 120} gains 120 gp,
        {"gp": -15} spends 15. With `to`, the (positive) amounts move from holder to them.

        Args:
            holder: "party" for the shared purse, or a character.
            change: Coins by kind: cp, sp, ep, gp, pp.
            reason: What happened.
            to: Who gets it, when handing coin over: "party", a character, or anyone else.
        """
        if to is not None:
            return _attempt(lambda: inv.give_coin(_holder(holder), _holder(to), change, reason))
        return _attempt(lambda: inv.coin(_holder(holder), change, reason))

    def link_item(item_id: int, world_item: str | None) -> str:
        """Say which world item one of the party's items is (keeping the party's name for it), or with
        world_item null that it's no world item at all, just a thing with a name.

        Args:
            item_id: The item's id from inventory.
            world_item: The world item's name or alias (see find_entities kind "item"), or null.
        """
        def run() -> str:
            if world_item is None:
                inv.unlink(item_id)
                return f"{inv.holding(item_id)['name']} is a plain item now."
            return inv.link(item_id, inv.world_item(world_item)) + "."
        return _attempt(run)

    def split_party_coin(reason: str = "") -> str:
        """Share the party's purse evenly among the characters; what doesn't divide stays with the party."""
        return _attempt(lambda: inv.split(reason))

    def define_item(name: str, bonuses: list[Bonus] | None = None, requires_attunement: bool = False,
                    value_gp: float = 0, party_knows: bool = True, item_id: int | None = None) -> str:
        """Say what an item does: the world item's definition, shared by every copy the party has.

        Its bonuses count for whoever has it equipped (and attuned, if it
        needs attunement), as bonuses do on a sheet: {target, amount}, e.g.
        {"target": "ac", "amount": 1}. With item_id, that holding is linked
        to the definition. party_knows false keeps it from the players until
        they identify it (they see the holding, not what it does).

        Args:
            name: The item, e.g. "Cloak of Protection". Made in the world if new.
            bonuses: What it adds to while equipped.
            requires_attunement: Whether it only works attuned.
            value_gp: What one is worth, in gold.
            party_knows: Whether the party knows what it does.
            item_id: A holding (from inventory) to link to it.
        """
        def run() -> str:
            m = ItemMechanics(requires_attunement=requires_attunement, bonuses=bonuses or [], value_gp=value_gp)
            linked = inv.holding(item_id)["item"] if item_id is not None else None
            target = linked["id"] if linked and linked["id"] else inv.find_item(name, aliases=True)
            entity = inv.define(name, m, party_knows, item_id=target, run_id=ctx.run())
            if item_id is not None:
                inv.link(item_id, entity)
            return f"{name}: {m.describe()}" + ("" if party_knows else " (the party doesn't know yet)")
        return _attempt(run)

    readers = [
        list_sources,
        outline,
        lookup,
        hidden_facts,
        find_entities,
        timeline,
        check_consistency,
        stat_block,
        rules,
        spells,
        *([encounter] if campaign.role == "dm" else []),  # putting fights together is the DM's
        treasure,
        roll_table,
        search_reference,
        read_reference,
        read_pages,
        list_sessions,
        recent_journal,
        get_character,
        inventory,
    ]
    writers = [add_recap, move_session, edit_session, delete_session, record_fact, end_fact, retract_fact, edit_fact, move_fact,
               party_learned, keep_from_party, merge_entities,
               add_journal_entry, move_journal_entry, delete_journal_entry, edit_journal_entry, set_alias, remove_alias, rename_entity,
               delete_entity, update_character, create_character, add_party_member, refresh_from_dndbeyond, add_items, change_item, give_item, sell_item, link_item, change_coin,
               split_party_coin, define_item, define_spell]
    assert {f.__name__ for f in writers} == set(WRITE_TOOLS), "WRITE_TOOLS names the tools that change things"
    return readers + (writers if writable else [])


# The tools that change the campaign: left out for a viewer, and only proposed during an ingest the DM reviews.
WRITE_TOOLS = (
    "add_recap", "move_session", "edit_session", "delete_session", "record_fact", "end_fact", "retract_fact", "edit_fact", "move_fact",
    "party_learned", "merge_entities",
    "keep_from_party", "add_journal_entry", "move_journal_entry", "delete_journal_entry", "edit_journal_entry", "set_alias", "remove_alias",
    "rename_entity", "delete_entity",
    "update_character", "create_character", "add_party_member", "refresh_from_dndbeyond", "add_items", "change_item",
    "give_item", "sell_item", "link_item", "change_coin", "split_party_coin", "define_item", "define_spell",
)
