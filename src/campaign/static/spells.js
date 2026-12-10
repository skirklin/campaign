// The campaign's spell catalog, from a sheet: the SRD's spells and the campaign's own.
//
// A sheet names its spells; the catalog says what each one is. Here you choose
// spells off a class's list (at a level up, or preparing for the day), up to
// the highest level the class can learn, with how many it knows or prepares;
// and say what a spell the catalog hasn't got is (another book, homebrew),
// or change how the campaign words one.

import { api, h, toast, bottomSheet, enc } from "./util.js";
import { renderMarkdown } from "./markdown.js";

export const CLASSES = ["Bard", "Cleric", "Druid", "Paladin", "Ranger", "Sorcerer", "Warlock", "Wizard"];
const SCHOOLS = ["Abjuration", "Conjuration", "Divination", "Enchantment", "Evocation", "Illusion", "Necromancy", "Transmutation"];
const ORDINAL = ["cantrip", "1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th"];

// "3rd-level evocation (ritual)", "Necromancy cantrip".
export function kindLine(info) {
  const school = info.school || "";
  const kind = info.level === 0 ? `${school} cantrip`.trim() : `${ORDINAL[info.level]}-level ${school.toLowerCase()}`.trim();
  return kind.charAt(0).toUpperCase() + kind.slice(1) + (info.ritual ? " (ritual)" : "");
}

// How it's cast, as label/value pairs.
export function facts(info) {
  return [
    ["Casting time", info.casting_time], ["Range", info.range], ["Components", info.components],
    ["Duration", info.duration && (info.concentration ? `Concentration, up to ${info.duration}` : info.duration)],
  ].filter(([, v]) => v);
}

export function factList(info) {
  const f = facts(info);
  return f.length > 0 && h("dl.spell-facts", f.map(([k, v]) => [h("dt", k), h("dd", v)]));
}

// The catalog in brief, fetched once per campaign while the page is open (and again after a change).
const catalogs = new Map();
export function catalog(slug, fresh = false) {
  if (fresh || !catalogs.has(slug)) {
    const p = api("GET", `/api/campaigns/${slug}/spells`).then((r) => r.spells);
    p.catch(() => catalogs.delete(slug));
    catalogs.set(slug, p);
  }
  return catalogs.get(slug);
}

const onList = (info, list) => (info?.classes || []).some((c) => c.toLowerCase() === list.toLowerCase());

// What a casting class has chosen, of what it may: cantrips, spells known, spells prepared, its spellbook.
// A spell counts for the class when it's on the class's list and the sheet doesn't say it's from elsewhere.
export function tally(cast, spells, infoOf) {
  const mine = spells.filter((sp) => !sp.source && onList(infoOf(sp), cast.list));
  const levelled = mine.filter((sp) => (infoOf(sp)?.level ?? 0) > 0);
  const parts = [];
  if (cast.cantrips != null) parts.push(`Cantrips ${mine.length - levelled.length}/${cast.cantrips}`);
  if (cast.known != null) parts.push(`Spells known ${levelled.length}/${cast.known}`);
  if (cast.prepares === "spellbook") parts.push(`Spellbook ${levelled.length}`);
  if (cast.prepared != null) parts.push(`Prepared ${levelled.filter((sp) => sp.prepared).length}/${cast.prepared}`);
  return parts;
}

export function castingLine(cast) {
  return cast.max_level ? `Up to ${ORDINAL[cast.max_level]}-level spells` : "No 1st-level spells yet";
}

// Choose spells for a sheet (a SheetView): off `cast`'s list (one of the sheet's spellcasting), or any spell.
// Ticking one puts it on the sheet; unticking takes it off. The view saves as it goes.
export async function choose(view, cast) {
  const slug = view.campaign.slug;
  let all;
  try {
    all = await catalog(slug);
  } catch (err) {
    return toast(err.message, true);
  }
  const casts = view.spellcasting;
  const canon = (sp) => view.spellInfo[sp.name]?.name ?? sp.name;
  const has = (name) => view.sheet.spells.some((sp) => canon(sp) === name);
  const listPick = h("select", { "aria-label": "Spell list" },
    casts.map((c, i) => h("option", { value: String(i) }, `${c.class} (${c.list} list)`)),
    h("option", { value: "any" }, "Any spell"));
  listPick.value = cast ? String(casts.indexOf(cast)) : "any";
  const search = h("input", { type: "search", placeholder: "Search spells", "aria-label": "Search spells",
    autocomplete: "off" });
  const status = h("p.picker-status.muted.small");
  const list = h("div.picker-list");
  const opened = new Set();

  const current = () => (listPick.value === "any" ? null : casts[Number(listPick.value)]);
  const updateStatus = () => {
    const c = current();
    status.textContent = c
      ? [`${c.class}: ${castingLine(c)}`, ...tally(c, view.sheet.spells, (sp) => view.spellInfo[sp.name])].join(" · ")
      : "Every spell in the campaign, from any list: for a feat, an item or a gift.";
  };

  const toggle = (s, on) => {
    const spells = view.sheet.spells;
    if (on && !has(s.name)) {
      const c = current();
      // A wizard's new spell goes in their spellbook, to prepare; everyone else's is ready (cantrips always are).
      spells.push({ name: s.name, prepared: s.level === 0 || c?.prepares !== "spellbook", source: "", spends: "", notes: "" });
      view.spellInfo[s.name] = s;
      view.changed(`added ${s.name}`);
    } else if (!on) {
      const i = spells.findIndex((sp) => canon(sp) === s.name);
      if (i >= 0) {
        spells.splice(i, 1);
        view.changed(`removed ${s.name}`);
      }
    }
    updateStatus();
  };

  const row = (s) => {
    const more = h("div.picker-more", { hidden: !opened.has(s.name) });
    const show = async () => {
      if (more.dataset.loaded) return;
      more.dataset.loaded = "1";
      try {
        const full = await api("GET", `/api/campaigns/${slug}/spells/${enc(s.name)}`);
        more.replaceChildren(h("div", factList(full), full.description ? h("div.spell-text", renderMarkdown(full.description)) : h("p.muted", "Nothing written about what it does."),
          s.origin !== "srd" && h("p.muted.small", s.origin === "changed" ? "The campaign's own wording." : "One of the campaign's own.")));
      } catch (err) {
        more.replaceChildren(h("p.muted", err.message));
      }
    };
    if (opened.has(s.name)) show();
    const tags = [s.concentration && "C", s.ritual && "R"].filter(Boolean).join(" ");
    return h("div.picker-row",
      h("label.picker-pick",
        h("input", { type: "checkbox", checked: has(s.name), onchange: (e) => toggle(s, e.target.checked) }),
        h("span.picker-name", s.name, tags && h("small.spell-tags", ` ${tags}`)),
        h("small.muted", [s.school, s.casting_time].filter(Boolean).join(" · "))),
      h("button.icon", { "aria-label": `What ${s.name} does`, "aria-expanded": String(opened.has(s.name)),
        onclick: (e) => {
          const open = more.hidden;
          more.hidden = !open;
          open ? opened.add(s.name) : opened.delete(s.name);
          e.currentTarget.setAttribute("aria-expanded", String(open));
          e.currentTarget.textContent = open ? "▴" : "▾";
          if (open) show();
        } }, opened.has(s.name) ? "▴" : "▾"),
      more);
  };

  const draw = () => {
    const c = current();
    const words = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const shown = all.filter((s) => (!c || (onList(s, c.list) && s.level <= c.max_level))
      && words.every((w) => s.name.toLowerCase().includes(w)));
    const out = [];
    let level = -1;
    for (const s of shown.slice(0, 400)) {
      if (s.level !== level) {
        level = s.level;
        out.push(h("h3", level === 0 ? "Cantrips" : `${ORDINAL[level]} level`));
      }
      out.push(row(s));
    }
    if (!shown.length) out.push(h("p.empty", words.length ? "No spell by that name here." : "Nothing on this list yet."));
    list.replaceChildren(...out);
    updateStatus();
  };
  listPick.addEventListener("change", draw);
  search.addEventListener("input", draw);

  const addOne = h("button", { type: "button", onclick: () => spellForm(slug, null, async (made) => {
    all = await catalog(slug, true);
    search.value = made.name;
    toggle(made, true);
    draw();
  }, { name: search.value.trim(), classes: current() ? [current().list] : [] }) }, "Not listed? Add a spell…");

  const dialog = bottomSheet(cast ? `Choose ${cast.class} spells` : "Choose spells",
    h("div.picker-controls", listPick, search), status, list,
    h("div.picker-foot", addOne, h("button.primary", { type: "button", onclick: () => dialog.close() }, "Done")));
  dialog.classList.add("spell-picker");
  dialog.addEventListener("close", () => view.refresh("spells"));
  draw();
}

// Say what a spell is: a new one for the campaign (`entry` null; `start` fills some in), or a change to
// one (`entry`: the catalog's, as GET .../spells/{name} gives it). onSaved(entry) once it's saved.
export function spellForm(slug, entry, onSaved, start = {}) {
  const s = entry || { name: "", level: 1, school: "", casting_time: "1 action", range: "", components: "",
    duration: "Instantaneous", concentration: false, ritual: false, description: "", classes: [], ...start };
  const srd = entry && entry.origin !== "campaign";  // the SRD's keeps its name
  const text = (key, label, opts = {}) => h("label.field", h("span", label),
    h("input", { name: key, value: s[key] || "", ...opts }));
  const check = (key, label) => h("label.mini", h("input", { type: "checkbox", name: key, checked: !!s[key] }), label);
  const form = h("form.spell-form",
    text("name", "Name", { required: true, disabled: srd, autocomplete: "off" }),
    h("div.spell-detail-grid",
      h("label.field", h("span", "Level"), h("select", { name: "level", value: String(s.level) },
        ORDINAL.map((o, l) => h("option", { value: String(l) }, l === 0 ? "Cantrip" : o)))),
      h("label.field", h("span", "School"), h("select", { name: "school", value: s.school },
        h("option", { value: "" }, "—"), SCHOOLS.map((x) => h("option", { value: x }, x)))),
      text("casting_time", "Casting time"), text("range", "Range"),
      text("components", "Components", { placeholder: "V, S, M (a feather)" }), text("duration", "Duration")),
    h("div.spell-flags", check("concentration", "Concentration"), check("ritual", "Ritual")),
    h("fieldset.spell-classes", h("legend", "On these classes' lists"),
      CLASSES.map((c) => h("label.mini", h("input", { type: "checkbox", name: "class", value: c,
        checked: (s.classes || []).includes(c) }), c))),
    h("label.field", h("span", "What it does"), h("textarea", { name: "description", rows: 7, value: s.description || "" })),
    h("div.actions",
      entry?.origin === "changed" && entry.can_edit && h("button", { type: "button", onclick: forget }, "Use the SRD's wording"),
      entry?.origin === "campaign" && entry.can_edit && !entry.casters?.length && h("button.danger", { type: "button", onclick: forget }, "Remove"),
      h("button.primary", { type: "submit" }, entry ? "Save" : "Add to the campaign")));
  const dialog = bottomSheet(entry ? `${entry.name}, in this campaign` : "A spell of the campaign's own",
    !entry && h("p.muted.small", "For a spell from another book, or homebrew: it joins the campaign's catalog, for every sheet."),
    entry && entry.origin === "srd" && h("p.muted.small", "This is the SRD's wording. Changing it here changes it for this campaign only."),
    form);
  dialog.classList.add("spell-form-sheet");
  if (entry && !entry.can_edit) {  // to read: changing it is for the campaign's editors, or whoever added it
    for (const el of form.elements) el.disabled = true;
    form.querySelector(".actions").replaceChildren(h("p.muted.small", "Only the campaign's editors, or whoever added it, can change it."));
  }

  async function forget() {  // the campaign's wording goes: the SRD's stands again, or the spell is gone
    try {
      const r = await api("DELETE", `/api/campaigns/${slug}/spells/${enc(entry.name)}`);
      toast(r.done);
      dialog.close();
      catalog(slug, true);
      onSaved(null);
    } catch (err) {
      toast(err.message, true);
    }
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = form.elements;
    const spell = {
      name: srd ? entry.name : f.name.value.trim(), level: Number(f.level.value), school: f.school.value,
      casting_time: f.casting_time.value.trim(), range: f.range.value.trim(), components: f.components.value.trim(),
      duration: f.duration.value.trim(), concentration: f.concentration.checked, ritual: f.ritual.checked,
      description: f.description.value.trim(),
      classes: [...form.querySelectorAll("input[name=class]:checked")].map((x) => x.value),
    };
    try {
      const saved = await api("PUT", `/api/campaigns/${slug}/spells`, { spell, replacing: entry ? entry.name : null });
      dialog.close();
      catalog(slug, true);
      onSaved(saved);
    } catch (err) {
      toast(err.message, true);
    }
  });
  return dialog;
}
