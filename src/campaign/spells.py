"""A campaign's spell catalog: every spell its characters can cast, and what each one is and does.

The SRD's spells are in every campaign's catalog (srd_rules.json); a campaign
adds its own: spells from other books, homebrew, or its own wording of an SRD
spell, which then stands for the SRD's there. A sheet names its spells and
keeps only what's the character's about each (prepared, where it comes from,
what it spends, notes); the catalog says what the spell is. So one spell reads
the same on every sheet, and choosing spells at a level up is choosing from
the class's list.

`casting(sheet)` says what each of a character's classes can choose: its
spell list, the highest level it can learn, and how many cantrips and spells
it knows or prepares, by the SRD's class tables.
"""

from __future__ import annotations

import json
from functools import cache, cached_property
from typing import Any

from . import rules
from .charsheet import CharacterSheet, FileSpell, FullSheet, SpellInfo
from .db import Store


class SpellError(ValueError):
    """A spell the catalog doesn't have, or a change to it that can't be made."""


@cache
def _srd() -> dict[str, SpellInfo]:
    """The SRD's spells, by key."""
    entries = json.loads(rules.PATH.read_text())["entries"]
    return {rules.key(e["name"]): SpellInfo.model_validate({f: e[f] for f in SpellInfo.model_fields})
            for e in entries if e["kind"] == "spell"}


def srd(name: str) -> SpellInfo | None:
    """The SRD's spell of this name, as the table names it ("Tasha's Hideous Laughter", "Water Walking")."""
    e = rules.find(name, "spell")
    return _srd()[rules.key(e["name"])] if e else None


class Catalog:
    """The spells of one campaign: its own, then the SRD's."""

    def __init__(self, store: Store, campaign_id: int):
        self.store = store
        self.campaign_id = campaign_id

    @cached_property
    def own(self) -> dict[str, dict[str, Any]]:
        """The campaign's own spells by key: {info, added_by, updated_at}."""
        return {r["key"]: {"info": SpellInfo.model_validate(r["definition"]), "added_by": r["added_by"],
                           "updated_at": r["updated_at"]} for r in self.store.campaign_spells(self.campaign_id)}

    def _key(self, name: str) -> str | None:
        """The catalog key of the spell called this, or None."""
        k = rules.key(name)
        if k in self.own:
            return k
        e = srd(name)
        return rules.key(e.name) if e else None

    def get(self, name: str) -> SpellInfo | None:
        k = self._key(name)
        return None if k is None else self.own[k]["info"] if k in self.own else _srd()[k]

    def origin(self, name: str) -> str | None:
        """"srd", "campaign" (its own), "changed" (its own wording of an SRD spell), or None."""
        k = self._key(name)
        if k is None:
            return None
        return ("changed" if k in _srd() else "campaign") if k in self.own else "srd"

    def entry(self, name: str) -> dict[str, Any] | None:
        """A spell as the app shows it: what it is, where it's from, and who may change it."""
        info = self.get(name)
        if info is None:
            return None
        k = self._key(name)
        return info.model_dump() | {"origin": self.origin(name), "added_by": self.own.get(k, {}).get("added_by")}

    def all(self) -> list[dict[str, Any]]:
        """Every spell, in brief (without its description), by level then name."""
        out = {k: v for k, v in _srd().items()} | {k: v["info"] for k, v in self.own.items()}
        return sorted(({**info.model_dump(exclude={"description"}),
                        "origin": ("changed" if k in _srd() else "campaign") if k in self.own else "srd"}
                       for k, info in out.items()), key=lambda s: (s["level"], s["name"].lower()))

    def search(self, query: str = "", cls: str = "", level: int | None = None, limit: int = 30) -> list[dict[str, Any]]:
        """Spells whose name has every word of `query` (then those whose text does), of a class's list and level."""
        words = [rules.key(w) for w in query.split() if rules.key(w)]
        pool = [s for s in self.all() if (not cls or cls.lower() in (c.lower() for c in s["classes"]))
                and (level is None or s["level"] == level)]
        named = [s for s in pool if all(w in rules.key(s["name"]) for w in words)]
        if len(named) < limit and words:
            seen = {s["name"] for s in named}
            named += [s for s in pool if s["name"] not in seen
                      and all(w in rules.key(self.get(s["name"]).description) for w in words)]
        return named[:limit]

    def define(self, info: SpellInfo, user_id: int | None = None, replacing: str | None = None) -> SpellInfo:
        """Add a spell to the campaign's own, or change one (`replacing`: its name, if it's being renamed).

        Changing an SRD spell gives the campaign its own wording of it, under the SRD's name.
        Renaming one of the campaign's spells renames it on the sheets that have it.
        """
        name = info.name.strip()
        if not name:
            raise SpellError("a spell needs a name")
        info = info.model_copy(update={"name": name})
        old = self._key(replacing) if replacing else None
        if replacing and old is None:
            raise SpellError(f"there's no spell {replacing!r} to change")
        new = rules.key(name)
        if old is not None and old != new:
            if old in _srd():
                raise SpellError(f"{_srd()[old].name} is the SRD's: it keeps its name")
            if self._key(name) is not None:
                raise SpellError(f"there's already a spell called {name}")
        elif old is None and (k := self._key(name)) is not None:
            new = k  # the spell this names: Tasha's Hideous Laughter is the SRD's Hideous Laughter
            if k in _srd():
                info = info.model_copy(update={"name": _srd()[k].name})
        self.store.put_spell(self.campaign_id, new, info.model_dump(), self.own.get(old or new, {}).get("added_by", user_id))
        if old is not None and old != new:
            self.store.delete_spell(self.campaign_id, old)
            self._rename_on_sheets(old, name)
        self.__dict__.pop("own", None)
        return info

    def forget(self, name: str) -> str:
        """Take one of the campaign's own spells out of its catalog: its wording of an SRD spell (the SRD's
        stands again), or a spell of its own that no sheet has. Says what happened."""
        k = self._key(name)
        if k is None or k not in self.own:
            raise SpellError(f"{name} isn't one of the campaign's own spells")
        if k not in _srd() and (who := self.casters(name)):
            raise SpellError(f"{', '.join(who)} {'has' if len(who) == 1 else 'have'} {name}: take it off their sheets first")
        self.store.delete_spell(self.campaign_id, k)
        self.__dict__.pop("own", None)
        return f"the SRD's {_srd()[k].name} stands again" if k in _srd() else f"{name} is gone from the catalog"

    def casters(self, name: str) -> list[str]:
        """The characters whose sheets have this spell."""
        k = self._key(name)
        return [ch["name"] for ch in self.store.characters(campaign_ids=[self.campaign_id])
                if ch["campaign_id"] == self.campaign_id and ch["sheet"]
                and any(self._key(sp["name"]) == k for sp in ch["sheet"].get("spells", []))]

    def _rename_on_sheets(self, old_key: str, name: str) -> None:
        for ch in self.store.characters(campaign_ids=[self.campaign_id]):
            if ch["campaign_id"] != self.campaign_id or not ch["sheet"]:
                continue
            spells = ch["sheet"].get("spells", [])
            if any(rules.key(sp["name"]) == old_key for sp in spells):
                sheet = ch["sheet"] | {"spells": [sp | {"name": name} if rules.key(sp["name"]) == old_key else sp
                                                  for sp in spells]}
                self.store.update_character(ch["id"], sheet, reason=f"the spell is called {name} now")

    def take(self, sheet: FullSheet, user_id: int | None = None) -> CharacterSheet:
        """The sheet as it's kept, its spells by name; spells new to the catalog join the campaign's own.
        Raises SpellError, adding nothing, for a spell the catalog doesn't have that doesn't say what it is."""
        new: dict[str, SpellInfo] = {}
        unknown = []
        for sp in sheet.spells:
            k = self._key(sp.name)
            if k in self.own and k not in _srd() and set(sp.classes) - set((new.get(k) or self.own[k]["info"]).classes):
                # The campaign's own spell, on a list it didn't know of yet (D&D Beyond says whose spell it was).
                info = new.get(k) or self.own[k]["info"]
                new[k] = info.model_copy(update={"classes": sorted(set(info.classes) | set(sp.classes))})
            elif k is None and rules.key(sp.name) not in new:
                if (info := sp.info()) is None:
                    unknown.append(sp.name)
                else:
                    new[rules.key(sp.name)] = info
        if unknown:
            raise SpellError(f"{', '.join(unknown)} {'isn' if len(unknown) == 1 else 'aren'}'t in the campaign's"
                             " spell catalog: add it first (or give its level and what it does)")
        for info in new.values():
            self.define(info, user_id, replacing=info.name if self.get(info.name) else None)
        return sheet.sheet()

    def resolve(self, sheet: CharacterSheet) -> dict[str, SpellInfo | None]:
        """What each of a sheet's spells is, by the name on the sheet."""
        return {sp.name: self.get(sp.name) for sp in sheet.spells}

    def file_spells(self, sheet: CharacterSheet) -> list[FileSpell]:
        """A sheet's spells written out in full, for a file that goes where this catalog isn't."""
        return [FileSpell.of(sp, self.get(sp.name)) for sp in sheet.spells]


# -- what a class can choose ---------------------------------------------------------------

# How each class that casts from the SRD's tables gets its spells: its ability, and whether it prepares them
# each day from its whole list ("list"), from its spellbook ("spellbook"), or knows them (None).
CASTERS = {
    "bard": ("cha", None), "cleric": ("wis", "list"), "druid": ("wis", "list"), "paladin": ("cha", "list"),
    "ranger": ("wis", None), "sorcerer": ("cha", None), "warlock": ("cha", None), "wizard": ("int", "spellbook"),
}
# Subclasses that cast wizard spells a third as well: (class, subclass) -> cantrips by level.
THIRD_CASTERS = {
    ("fighter", "eldritch knight"): [0, 0] + [2] * 7 + [3] * 11,
    ("rogue", "arcane trickster"): [0, 0] + [3] * 7 + [4] * 11,
}
THIRD_KNOWN = [0, 0, 3, 4, 4, 4, 5, 6, 6, 7, 8, 8, 9, 10, 10, 11, 11, 11, 12, 13]
THIRD_MAX = [0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 2, 2, 3, 3, 3, 3, 3, 3, 4, 4]


@cache
def _tables() -> dict[str, dict[str, Any]]:
    return {k.lower(): v for k, v in json.loads(rules.PATH.read_text())["classes"].items()}


def casting(sheet: CharacterSheet) -> list[dict[str, Any]]:
    """For each of their classes that casts spells: {class, list (the spell list it chooses from), ability,
    max_level (the highest spell level it can learn now), cantrips and known (how many, or None), prepares
    ("list", "spellbook" or None), prepared (how many it prepares, or None)}."""
    out = []
    for c in sheet.classes:
        name, sub, lvl = c.name.strip().lower(), c.subclass.strip().lower(), c.level
        if name in CASTERS and name in _tables():
            ability, prepares = CASTERS[name]
            t = _tables()[name]
            if "pact" in t:
                max_level = t["pact"][lvl - 1][1]
            else:
                max_level = max((i + 1 for i, n in enumerate(t["slots"][lvl - 1]) if n), default=0)
            cantrips = t["cantrips"][lvl - 1] if "cantrips" in t else None
            known = t["known"][lvl - 1] if "known" in t else None
            prepared = None
            if prepares:
                prepared = max(1, sheet.mod(ability) + (lvl // 2 if name == "paladin" else lvl))
            out.append({"class": c.name, "list": name.title(), "ability": ability, "max_level": max_level,
                        "cantrips": cantrips, "known": known, "prepares": prepares, "prepared": prepared})
        elif (name, sub) in THIRD_CASTERS:
            out.append({"class": c.name, "list": "Wizard", "ability": "int", "max_level": THIRD_MAX[lvl - 1],
                        "cantrips": THIRD_CASTERS[(name, sub)][lvl - 1], "known": THIRD_KNOWN[lvl - 1],
                        "prepares": None, "prepared": None})
    return out
