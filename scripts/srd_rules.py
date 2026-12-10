"""Build src/campaign/srd_rules.json, the rules of 5e things, from the SRD 5.1.

    git clone https://github.com/thejasonvu/dnd-5e-srd
    git clone https://github.com/5e-bits/5e-database
    uv run python scripts/srd_rules.py dnd-5e-srd/markdown 5e-database/src/2014/en/5e-SRD-Spells.json

Magic items are taken whole, as the SRD words them; weapons, armor and
adventuring gear from their tables, with the gear's own descriptions and the
weapon properties a weapon has; each spellcasting class's table (cantrips and
spells known, slots by level) from the classes. All of that from the SRD's
markdown. Spells come from 5e-database's SRD spells, which the markdown is
missing some of (Counterspell, Eldritch Blast): each as the SRD words it, with
its particulars (school, casting time, range…) and the classes whose list it's
on, for the spell catalog (spells.py). SRD 5.1 © Wizards of the Coast, CC BY 4.0.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "campaign" / "srd_rules.json"


def headed(text: str, level: str = "####") -> list[tuple[str, str]]:
    """(heading, body) for each `level` heading in text; deeper headings stay in the body."""
    parts = re.split(rf"^{level} (.+)$", text, flags=re.M)
    return [(parts[i].strip(), parts[i + 1].strip()) for i in range(1, len(parts), 2)]


def split_subtitle(body: str) -> tuple[str, str]:
    """The italic line under a heading ("*Wondrous item, rare*") and the rest."""
    m = re.match(r"\*([^*\n]+)\*\s*\n", body)
    return (m.group(1).strip(), body[m.end():].strip()) if m else ("", body)


def table_rows(block: str, raw: bool = False) -> tuple[list[str], list[list[str]]]:
    lines = [l for l in block.splitlines() if l.startswith("|")]
    if len(lines) < 3:
        return [], []
    cells = lambda l: [c if raw else c.strip() for c in l.strip().strip("|").split("|")]  # noqa: E731
    return cells(lines[0]), [cells(l) for l in lines[2:]]


def sections(text: str, level: str) -> dict[str, str]:
    return dict(headed(text, level))


def bold_paragraphs(text: str) -> dict[str, str]:
    """***Name.*** paragraphs, by name, each with the paragraphs that follow it up to the next one."""
    out: dict[str, str] = {}
    name = None
    for para in re.split(r"\n\s*\n", text):
        if m := re.match(r"\*\*\*(.+?)\.?\*\*\*\s*(.*)", para.strip(), flags=re.S):
            name = m.group(1).strip().rstrip(".")
            out[name] = m.group(2).strip()
        elif name and para.strip() and not para.lstrip().startswith(("|", "#")):
            out[name] += "\n\n" + para.strip()
        else:
            name = None
    return out


def paragraphs(lines: list[str]) -> str:
    """5e-database's lines of a spell as markdown: a table's rows, or a list's items, together; its headings bold."""
    out: list[str] = []
    for line in lines:
        line = re.sub(r"^#+\s*(.+)$", r"**\1**", line.strip())
        if out and line[:1] in "|-" and out[-1].split("\n")[-1][:1] == line[:1]:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return "\n\n".join(out)


def spell(s: dict) -> dict:
    """A spell as the rules tell it (text, its particulars on one line) and as the catalog keeps it."""
    level, school, ritual = s["level"], s["school"]["name"], s["ritual"]
    ordinal = ORDINALS[level - 1] if level else ""
    subtitle = (f"{ordinal}-level {school.lower()}" if level else f"{school} cantrip") + (" (ritual)" if ritual else "")
    material = (s.get("material") or "").rstrip(".")
    material = material[:1].lower() + material[1:]  # "M (a tiny ball of bat guano)", as the book prints it
    components = [f"M ({material})" if c == "M" and material else c for c in s["components"]]
    duration, concentration = s["duration"], s["concentration"]
    if concentration:  # "Up to 1 minute": as long as they keep concentrating
        duration = re.sub(r"(?i)^up to ", "", duration)
    description = paragraphs(s["desc"])
    if s.get("higher_level"):
        description += "\n\n**At Higher Levels.** " + paragraphs(s["higher_level"])
    said = f"Concentration, up to {duration}" if concentration else duration
    text = (f"**Casting Time:** {s['casting_time']} · **Range:** {s['range']} · **Components:** {', '.join(components)}"
            f" · **Duration:** {said}\n\n{description}")
    return {"name": s["name"], "kind": "spell", "subtitle": subtitle, "text": text, "level": level, "school": school,
            "ritual": ritual, "casting_time": s["casting_time"], "range": s["range"], "components": ", ".join(components),
            "duration": duration, "concentration": concentration, "description": description,
            "classes": sorted(c["name"] for c in s["classes"])}


ORDINALS = ["1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th"]


def number(cell: str) -> int:
    cell = cell.strip()
    return int(re.match(r"\d+", cell).group()) if re.match(r"\d", cell) else 0


def class_tables(text: str) -> dict[str, dict]:
    """Each spellcasting class's table, by class level: cantrips and spells known, slots of each level
    (a warlock's pact slots: how many, and of what level)."""
    out: dict[str, dict] = {}
    for m in re.finditer(r"^#### The (\w+)\s*\n(?:[^|\n]*\n)*?(\|.+?)\n\n", text, flags=re.M | re.S):
        head, rows = table_rows(m.group(2))
        head = [h.strip() for h in head]
        if "1st" not in head and "Slot Level" not in head:
            continue
        col = lambda name: head.index(name) if name in head else None  # noqa: E731
        t: dict = {}
        if col("Cantrips Known") is not None:
            t["cantrips"] = [number(r[col("Cantrips Known")]) for r in rows]
        if col("Spells Known") is not None:
            t["known"] = [number(r[col("Spells Known")]) for r in rows]
        # The Bard's table here has those two headers the wrong way round: nobody knows 20 cantrips.
        if "cantrips" in t and "known" in t and t["cantrips"][-1] > t["known"][-1]:
            t["cantrips"], t["known"] = t["known"], t["cantrips"]
        if "Slot Level" in head:
            t["pact"] = [[number(r[col("Spell Slots")]), number(r[col("Slot Level")])] for r in rows]
        else:
            t["slots"] = [[number(r[col(o)]) if col(o) is not None else 0 for o in ORDINALS] for r in rows]
        out[m.group(1)] = t
    return out


def read(path: Path) -> str:
    return path.read_text().replace("\r\n", "\n")


def build(md: Path, spells: Path) -> dict:
    entries: list[dict] = []
    items = read(md / "10 magic items.md")
    for name, body in headed(items):
        subtitle, text = split_subtitle(body)
        entries.append({"name": name, "kind": "magic item", "subtitle": subtitle, "text": text})

    entries += [spell(s) for s in json.loads(spells.read_text())]

    gear = read(md / "04 equipment.md")
    props = bold_paragraphs(gear[gear.index("### Weapon Properties"):gear.index("#### Improvised Weapons")])
    specials = bold_paragraphs(gear[gear.index("#### Special Weapons"):gear.index("### Weapons List")])
    for title, block in sections(gear, "#####").items():
        head, rows = table_rows(block)
        if title.endswith("Weapons") and head[:1] == ["Name"]:
            for name, cost, damage, weight, properties in rows:
                if not cost:
                    continue
                said = [p for p in props if p != "Range" and re.search(rf"\b{p.lower()}\b", properties.lower())]
                text = f"**{damage}** · {properties} · {cost}, {weight}"
                if name in specials:
                    text += f"\n\n{specials[name]}"
                text += "".join(f"\n\n***{p}.*** {props[p]}" for p in said)
                entries.append({"name": name, "kind": "weapon", "subtitle": title.rstrip("s").lower().capitalize(), "text": text})
        elif title in ("Light Armor", "Medium Armor", "Heavy Armor", "Shield"):
            for name, cost, ac, strength, stealth, weight in rows:
                bits = [f"**AC {ac}**", f"{cost}, {weight}"]
                if strength != "—":
                    bits.append(f"needs {strength}, or speed drops by 10 feet")
                if stealth != "—":
                    bits.append("disadvantage on Stealth")
                entries.append({"name": name, "kind": "armor", "subtitle": title if title == "Shield" else title.lower().capitalize(),
                                "text": " · ".join(bits)})
    about = bold_paragraphs(gear[gear.index("Adventuring Gear\n---"):gear.index("##### Adventuring Gear")])
    head, rows = table_rows(sections(gear, "#####")["Adventuring Gear"], raw=True)
    group = ""
    for name, cost, weight in rows:
        indented, name, cost, weight = name.startswith("  "), name.strip(), cost.strip(), weight.strip()
        if not cost:  # a heading row inside the table: "*Arcane focus*"
            group = name.strip("* ")
            continue
        if not indented:
            group = ""
        if name.lower().startswith("potion of healing"):
            continue  # a magic item, there
        plain = re.sub(r"\s*\(.*\)$", "", name).strip()
        desc = about.get(plain) or about.get(plain.title()) or next(
            (v for k, v in about.items() if k.lower() == plain.lower() or k.lower().startswith(plain.lower().split(",")[0])), "")
        text = f"{cost}, {weight}" + (f"\n\n{desc}" if desc else "")
        entries.append({"name": name.strip(), "kind": "gear", "subtitle": group or "Adventuring gear", "text": text})
    for e in entries:  # bold italics as bold: the app's markdown doesn't nest them
        e["text"] = re.sub(r"\*\*\*(.+?)\*\*\*", r"**\1**", e["text"])
    return {
        "license": "SRD 5.1 © Wizards of the Coast, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/), "
                   "via github.com/thejasonvu/dnd-5e-srd and github.com/5e-bits/5e-database.",
        "entries": entries,
        "classes": class_tables(read(md / "02 classes.md")),
    }


if __name__ == "__main__":
    data = build(Path(sys.argv[1]), Path(sys.argv[2]))
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=0) + "\n")
    kinds: dict[str, int] = {}
    for e in data["entries"]:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    print(OUT, kinds)
