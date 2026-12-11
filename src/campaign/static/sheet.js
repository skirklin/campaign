// Character list and the editable character sheet.
//
// The sheet is built once and edited in place: every input writes into
// `this.sheet` and schedules a debounced save. The server validates and
// returns the derived numbers (modifiers, skills, AC, attacks, DCs), each
// with the parts it adds up from, which are patched into elements marked
// `data-d` so typing never loses focus; clicking one shows its parts. Only
// list sections re-render, when rows are added or removed.
//
// That's Edit mode. Play mode (play.js) is the same sheet laid out for the
// table; the sheet opens in whichever this device used last.

import { api, h, toast, sign, getPath, setPath, debounce, sessionNames, busy, inCampaign, enc } from "./util.js";
import { InventoryView } from "./inventory.js";
import { renderMarkdown } from "./markdown.js";
import { choose, spellForm, tally, castingLine, kindLine, factList } from "./spells.js";

export const ABILITIES = ["str", "dex", "con", "int", "wis", "cha"];
export const ABILITY_NAMES = { str: "Strength", dex: "Dexterity", con: "Constitution", int: "Intelligence", wis: "Wisdom", cha: "Charisma" };
export const SKILLS = {
  acrobatics: "dex", "animal handling": "wis", arcana: "int", athletics: "str", deception: "cha",
  history: "int", insight: "wis", intimidation: "cha", investigation: "int", medicine: "wis",
  nature: "int", perception: "wis", performance: "cha", persuasion: "cha", religion: "int",
  "sleight of hand": "dex", stealth: "dex", survival: "wis",
};
export const CONDITIONS = [
  "blinded", "charmed", "deafened", "exhaustion", "frightened", "grappled", "incapacitated", "invisible",
  "paralyzed", "petrified", "poisoned", "prone", "restrained", "stunned", "unconscious", "concentrating",
];
const RECHARGE = ["", "short rest", "long rest", "dawn"];
const ATTACK_ABILITIES = { str: "STR", dex: "DEX", finesse: "Finesse", spell: "Spell", con: "CON", int: "INT", wis: "WIS", cha: "CHA", none: "None" };
// Where a bonus can apply, grouped for the picker (the server's BONUS_TARGETS).
export const BONUS_TARGETS = [
  ["Defense & movement", [["ac", "AC"], ["hp_max", "Max HP"], ["speed", "Speed"], ["initiative", "Initiative"]]],
  ["Attacks", [["attack", "All attack rolls"], ...ABILITIES.map((a) => [`attack:${a}`, `${a.toUpperCase()} attack rolls`]),
    ["damage", "All damage"], ...ABILITIES.map((a) => [`damage:${a}`, `${a.toUpperCase()} attack damage`])]],
  ["Saves", [["save", "All saves"], ...ABILITIES.map((a) => [`save:${a}`, `${ABILITY_NAMES[a]} save`])]],
  ["Checks", [["skill", "All skills"], ...ABILITIES.map((a) => [`check:${a}`, `${ABILITY_NAMES[a]} checks`]),
    ...Object.keys(SKILLS).map((k) => [`skill:${k}`, k[0].toUpperCase() + k.slice(1)]), ["passive_perception", "Passive Perception"]]],
  ["Spells", [["spell_dc", "Spell save DC"], ["spell_attack", "Spell attack"]]],
  ["Ability scores", [...ABILITIES.map((a) => [`score:${a}`, `${ABILITY_NAMES[a]} score +`]),
    ...ABILITIES.map((a) => [`score_set:${a}`, `${ABILITY_NAMES[a]} score at least`])]],
];
export const COINS = ["cp", "sp", "ep", "gp", "pp"];
// Common choices made when attacking, ready to add (amounts can be edited after).
const ATTACK_OPTION_PRESETS = {
  "Reckless Attack": { name: "Reckless Attack", applies_to: ["str", "melee"], advantage: "advantage",
    note: "Attacks against you have advantage until your next turn." },
  "Great Weapon Master": { name: "Great Weapon Master", applies_to: ["heavy", "melee"], to_hit: -5, damage: 10 },
  "Sharpshooter": { name: "Sharpshooter", applies_to: ["ranged", "weapon"], to_hit: -5, damage: 10 },
  "Blank": {},
};

export function characterCard(c) {
  if (!c.in_app) {
    return h("a.card.char-card.elsewhere", { href: `#/characters/${c.id}` },
      h("strong", c.name),
      h("span.muted", sheetPlace(c.sheet_url)),
      c.player && h("span.muted.small", c.player.email));
  }
  return h("a.card.char-card", { href: `#/characters/${c.id}` },
    h("strong", c.name),
    h("span.muted", [c.species, c.summary].filter(Boolean).join(" · ") || "—"),
    hpBar(c.hp),
    c.player && h("span.muted.small", c.player.email),
  );
}

// Where a sheet kept outside the app lives, in words: "Sheet on D&D Beyond".
function sheetPlace(url) {
  if (!url) return "Sheet kept elsewhere";
  try {
    const host = new URL(url).hostname.replace(/^www\./, "");
    return host.endsWith("dndbeyond.com") ? "Sheet on D&D Beyond" : `Sheet on ${host}`;
  } catch {
    return "Sheet kept elsewhere";
  }
}

// -- adding a character, and reading in a sheet ------------------------------------
// A character is created here (a blank sheet, named as it's made) or imported: read from D&D Beyond,
// a scan, a character file or another campaign, or added with their sheet kept elsewhere (paper)
// so the app tracks what they carry. One kept elsewhere can have its sheet read in later, the same ways.

// The party page's two ways to add one. scan(file) starts reading a scan into a new character;
// copyable: the user's characters in other campaigns.
export function addCharacter(campaign, { scan, copyable = [] }) {
  const panels = {
    create: () => createForm(campaign),
    import: () => h("div.add-flow-panel",
      importOptions({ campaign }, {
        scan,
        extra: [copyable.length > 0 && copyOption(campaign, copyable), elsewhereOption(campaign)],
      })),
  };
  const body = h("div.add-flow-body");
  const buttons = {};
  let showing = null;
  const show = (which) => {
    showing = showing === which ? null : which;
    for (const [k, b] of Object.entries(buttons)) b.setAttribute("aria-pressed", String(k === showing));
    body.replaceChildren(showing ? panels[showing]() : "");
    body.querySelector("input:not([type=file])")?.focus();
  };
  buttons.create = h("button.primary", { type: "button", onclick: () => show("create") }, "+ Create a character");
  buttons.import = h("button", { type: "button", onclick: () => show("import") }, "Import a character");
  return h("section.add-flow", h("div.add-flow-buttons", buttons.create, buttons.import), body);
}

const openCharacter = (r) => (location.hash = `#/characters/${r.id}`);

// A new, blank sheet: its name is the one thing it needs.
function createForm(campaign) {
  const name = h("input", { placeholder: "Their name", required: true, "aria-label": "Character name" });
  return h("form.add-flow-panel.create-character", {
    onsubmit: async (e) => {
      e.preventDefault();
      const btn = e.target.querySelector("button[type=submit]");
      busy(btn, true);
      try {
        openCharacter(await api("POST", "/api/characters", { name: name.value.trim(), campaign: campaign.slug }));
      } catch (err) {
        toast(err.message, true);
      }
      busy(btn, false);
    },
  },
    h("div.inline-form", name, h("button.primary", { type: "submit" }, "Create")),
    h("p.muted.small", "A blank sheet, filled in here: its numbers work themselves out as you go."));
}

// The ways to read in a sheet: into a new character (target {campaign}), or into one whose sheet is kept
// elsewhere (target {character}, its page's data). scan(file) starts reading a scan; extra: more options.
function importOptions(target, { scan, extra = [] }) {
  const ch = target.character;
  const done = ch ? () => rerender(ch.id) : openCharacter;
  return h("div.import-options", ddbOption(target, done), scanOption(scan), fileOption(target, done), extra);
}

function option(title, about, ...body) {
  return h("div.import-option", h("h3", title), about && h("p.muted.small", about), ...body);
}

function ddbOption(target, done) {
  const ch = target.character;
  const link = h("input", { type: "url", value: ch && ddbId(ch.sheet_url) ? ch.sheet_url : "",
    placeholder: "https://www.dndbeyond.com/characters/…", "aria-label": "D&D Beyond link" });
  const url = ch ? `/api/characters/${ch.id}/dndbeyond` : `/api/campaigns/${target.campaign.slug}/characters/from-dndbeyond`;
  const read = async (btn, body) => {
    busy(btn, true);
    try {
      done(await api("POST", url, body));
    } catch (err) {
      toast(err.message, true);
    }
    busy(btn, false);
  };
  const dataLink = h("span");
  const box = h("textarea", { rows: 4, placeholder: "Paste everything the page shows, from { to }", "aria-label": "D&D Beyond data" });
  const sync = () => {
    const id = ddbId(link.value);
    dataLink.replaceChildren(id ? h("a", { href: ddbData(id), target: "_blank", rel: "noopener" }, "its data")
      : "its data (put their link above to get it)");
  };
  link.addEventListener("input", sync);
  sync();
  return option("From D&D Beyond",
    "Their sheet stays on D&D Beyond: it's read in now, and again whenever you refresh it.",
    h("div.inline-form", link, h("button.primary", { type: "button",
      onclick: (e) => (link.value.trim() ? read(e.currentTarget, { link: link.value.trim() })
        : toast("Put their D&D Beyond link in first", true)) }, "Read it")),
    h("details.ddb-paste",
      h("summary.small", "Not public on D&D Beyond? Paste its data"),
      h("p.small.muted", "Someone who can see the character on D&D Beyond (signed in there) opens ", dataLink,
        ", selects all, copies and pastes it here. Nothing is signed in from the app."),
      box,
      h("button", { type: "button", onclick: (e) => box.value.trim()
        && read(e.currentTarget, { link: link.value.trim() || null, data: box.value }) }, "Read pasted data")));
}

function scanOption(scan) {
  const file = h("input", { type: "file", accept: ".pdf,.png,.jpg,.jpeg,.webp", hidden: true });
  const btn = h("button", { type: "button", onclick: () => file.click() }, "Choose a scan or PDF…");
  file.addEventListener("change", async () => {
    if (!file.files[0]) return;
    busy(btn, true);
    try {
      await scan(file.files[0]);
    } catch (err) {
      toast(err.message, true);
    }
    busy(btn, false);
    file.value = "";
  });
  return option("From a paper sheet",
    "A photo or PDF of it. The assistant reads it into a sheet you can then correct; it takes a minute or two "
      + "and carries on if you leave the page.", h("p", btn, file));
}

function fileOption(target, done) {
  const ch = target.character;
  const file = h("input", { type: "file", accept: ".json,application/json", hidden: true });
  const btn = h("button", { type: "button", onclick: () => file.click() }, "Choose a character file…");
  file.addEventListener("change", async () => {
    if (!file.files[0]) return;
    const fd = new FormData();
    fd.append("file", file.files[0]);
    if (!ch) fd.append("campaign", target.campaign.slug);
    busy(btn, true);
    try {
      done(await api("POST", ch ? `/api/characters/${ch.id}/import` : "/api/characters/import", fd));
    } catch (err) {
      toast(err.message, true);
    }
    busy(btn, false);
    file.value = "";
  });
  return option("From a character file", "One exported from this app (Export, on a sheet), with what they carry.",
    h("p", btn, file));
}

function copyOption(campaign, copyable) {
  const pick = h("select", { "aria-label": "Character to copy" },
    copyable.map((x) => h("option", { value: x.id }, `${x.name} (${x.campaign.name})`)));
  return option("From another campaign", "One of yours, as a separate copy that changes on its own.",
    h("div.inline-form", pick, h("button", { type: "button", onclick: async (e) => {
      const b = e.currentTarget;
      busy(b, true);
      try {
        openCharacter(await api("POST", `/api/characters/${pick.value}/copy`, { campaign: campaign.slug }));
      } catch (err) {
        toast(err.message, true);
      }
      busy(b, false);
    } }, "Copy here")));
}

// No sheet in the app: what they carry is tracked, and their sheet can be read in later.
function elsewhereOption(campaign) {
  const name = h("input", { placeholder: "Their name", required: true, "aria-label": "Character name" });
  const url = h("input", { type: "url", placeholder: "Link to their sheet (optional)", "aria-label": "Link to their sheet" });
  return option("Keep their sheet elsewhere",
    "On paper or another site. The app tracks what they carry; their sheet can be read in later.",
    h("form.inline-form", {
      onsubmit: async (e) => {
        e.preventDefault();
        try {
          openCharacter(await api("POST", "/api/characters", { name: name.value.trim(), campaign: campaign.slug,
            in_app: false, sheet_url: url.value.trim() }));
        } catch (err) {
          toast(err.message, true);
        }
      },
    }, name, url, h("button", { type: "submit" }, "Add")));
}

// For a character whose sheet is kept elsewhere: a blank sheet here, keeping what they carry.
function blankOption(data) {
  return option("Start a blank sheet here", "Filled in by hand from now on; what they carry stays as it is.",
    h("p", h("button", { type: "button", onclick: async (e) => {
      const b = e.currentTarget;
      busy(b, true);
      try {
        await api("POST", `/api/characters/${data.id}/sheet`);
        rerender(data.id);
      } catch (err) {
        toast(err.message, true);
        busy(b, false);
      }
    } }, "Start a sheet")));
}

// -- who plays them ---------------------------------------------------------------------
// The campaign's owners give a character to a member, or to nobody (then the table looks after it),
// or make an invite: whoever takes it joins as a player and plays them.
export function playerLine(data) {
  if (!data.can_assign) return data.player ? h("p.muted.small.player-line", `Played by ${data.player.email}`) : "";
  const box = h("div.player-line");
  const set = async (userId) => {
    try {
      await api("PUT", `/api/characters/${data.id}/player`, { user_id: userId });
      rerender(data.id);
    } catch (err) {
      toast(err.message, true);
    }
  };
  const closed = () => box.replaceChildren(h("p.muted.small",
    data.player ? `Played by ${data.player.email}` : "Nobody here plays them: the table looks after what they carry.",
    " ", h("button.link.keep-enabled.accent", { type: "button", onclick: open }, "Change")));
  const open = async () => {
    let members;
    try {
      members = (await api("GET", `/api/campaigns/${data.campaign.slug}/members`)).members;
    } catch (err) {
      toast(err.message, true);
      return;
    }
    const pick = h("select", { "aria-label": "Who plays them", onchange: (e) => set(e.target.value ? Number(e.target.value) : null) },
      h("option", { value: "" }, "Nobody: the table's"),
      members.map((m) => h("option", { value: m.user_id, selected: m.user_id === data.player?.id }, m.email)));
    const email = h("input", { type: "email", placeholder: "Their Google account (optional)", "aria-label": "Email" });
    const result = h("div");
    const invite = h("form.inline-form", {
      onsubmit: async (e) => {
        e.preventDefault();
        try {
          const r = await api("POST", `/api/characters/${data.id}/invite`, { email: email.value.trim() || null });
          const link = h("input", { value: r.url, readonly: true, "aria-label": "Invite link", onfocus: (ev) => ev.target.select() });
          result.replaceChildren(
            h("p.small", `Send this link. Whoever takes it joins as a player and plays ${data.name}. It's shown only once.`),
            h("div.invite-link", link, h("button", { type: "button",
              onclick: () => navigator.clipboard.writeText(r.url).then(() => toast("Copied"), () => link.select()) }, "Copy")));
        } catch (err) {
          toast(err.message, true);
        }
      },
    }, email, h("button", { type: "submit" }, "Make an invite link"));
    box.replaceChildren(h("div.card.player-panel",
      h("label.field", h("span", "Played by"), pick),
      h("h3", "Or invite someone new to play them"), invite, result,
      h("div.actions", h("button", { type: "button", onclick: closed }, "Done"))));
  };
  closed();
  return box;
}

function hpBar(hp) {
  const pct = hp.max ? Math.max(0, Math.min(100, (100 * hp.current) / hp.max)) : 0;
  const level = pct <= 25 ? "low" : pct <= 50 ? "mid" : "ok";
  return h("div.hpbar", { title: `${hp.current}/${hp.max} HP` },
    h(`div.hpbar-fill.${level}`, { style: `width:${pct}%` }),
    h("span", `${hp.current}/${hp.max}${hp.temp ? ` +${hp.temp}` : ""}`),
  );
}

export async function sheetView(id) {
  const [data, { PlayView, preferredMode }] = await Promise.all([api("GET", `/api/characters/${id}`), import("./play.js")]);
  inCampaign(data.campaign);
  if (data.sheet === null) return memberView(data);
  // A new, empty character opens in Edit: there's nothing to play yet.
  const play = preferredMode() === "play" && data.sheet.classes.length > 0;
  const view = new (play ? PlayView : SheetView)(data).el;
  return data.sheet_source === "dndbeyond" ? h("div.mirrored", mirrorPanel(data), view) : view;
}

export class SheetView {
  constructor({ id, campaign, can_edit, entity_id, copied_from, sheet, derived, spells, spellcasting, log, files, inventory,
    player, can_assign }) {
    this.id = id;
    this.campaign = campaign;
    this.entityId = entity_id;
    this.copiedFrom = copied_from;
    this.canEdit = can_edit;
    this.sheet = sheet;
    this.derived = derived;
    this.spellInfo = spells;  // what each of their spells is, from the campaign's catalog, by the name on the sheet
    this.spellcasting = spellcasting;  // what each of their casting classes can choose
    this.log = log;
    this.files = files || [];
    this.inventory = inventory;  // what they carry and their purse, in the party's inventory
    this.player = player;  // who plays them (with sign-in on), and whether this user decides that
    this.canAssign = can_assign;
    this.playerEl = playerLine({ id, name: sheet.name, campaign, player, can_assign });
    this.reasons = new Set();
    this.queue = Promise.resolve();
    this.sections = {};
    this.openSpells = new Set();  // spells whose details are open, by the spell itself
    this.scheduleSave = debounce(() => this.flush(), 600);
    this.el = this.render();
    this.updateDerived();
    if (!this.canEdit) this.lock();
    this.loadWorld();
  }

  // -- the character in its campaign's world ---------------------------------

  async loadWorld() {
    if (!this.worldBox) return;
    try {
      const [e, name] = await Promise.all([api("GET", `/api/campaigns/${this.campaign.slug}/entities/${this.entityId}`),
        sessionNames(this.campaign.slug)]);
      const items = e.timeline;
      this.worldBox.replaceChildren(items.length
        ? h("ul.timeline", items.map((i) => h("li",
            h("span.session-num", name(i.session)), " ",
            i.change === "ended" ? h("s", i.statement) : i.statement)))
        : h("p.muted", "Nothing recorded yet. Session ingests and chats add to this."));
    } catch (err) {
      this.worldBox.replaceChildren(h("p.muted", err.message));
    }
  }

  async copyTo() {
    const others = (await api("GET", "/api/campaigns")).filter((c) => c.slug !== this.campaign.slug);
    if (!others.length) return toast("You're not in any other campaign to copy this character to.", true);
    const pick = h("select", { "aria-label": "Campaign" }, others.map((c) => h("option", { value: c.slug }, c.name)));
    const dialog = h("dialog.copy-dialog",
      h("form", { method: "dialog" },
        h("h3", `Copy ${this.sheet.name} to…`),
        pick,
        h("p.muted.small", "The copy is a separate sheet in that campaign: changes to one don't touch the other."),
        h("div.actions", h("button", { value: "cancel" }, "Cancel"), h("button.primary", { value: "copy" }, "Copy"))));
    dialog.addEventListener("close", async () => {
      dialog.remove();
      if (dialog.returnValue !== "copy") return;
      try {
        const r = await api("POST", `/api/characters/${this.id}/copy`, { campaign: pick.value });
        location.hash = `#/characters/${r.id}`;
      } catch (err) {
        toast(err.message, true);
      }
    });
    document.body.append(dialog);
    dialog.showModal();
  }

  // Someone else's sheet: readable, not editable. Export still works.
  lock(root = this.el) {
    if (root === this.el) {
      this.el.classList.add("read-only");
      this.status.textContent = "Read only";
    }
    for (const el of root.querySelectorAll("input, select, textarea, button")) {
      if (!el.classList.contains("keep-enabled")) el.disabled = true;
    }
  }

  // The scan the sheet was read from (and anything else attached), to check the sheet against.
  filesLine() {
    const input = h("input", { type: "file", accept: ".pdf,.png,.jpg,.jpeg,.webp", hidden: true,
      onchange: async () => {
        const fd = new FormData();
        fd.append("file", input.files[0]);
        try {
          this.replaceWith(await api("POST", `/api/characters/${this.id}/files`, fd));
        } catch (err) {
          toast(err.message, true);
        }
      } });
    const remove = async (f) => {
      if (!confirm(`Remove ${f.name} from this character?`)) return;
      await api("DELETE", `/api/characters/${this.id}/files/${f.id}`);
      this.reload();
    };
    return h("p.files-line.small",
      this.files.length > 0 && h("span.muted", this.files.length > 1 ? "Scans: " : "Scan: "),
      this.files.map((f, i) => [i > 0 && " · ",
        h("a", { href: f.url, target: "_blank", rel: "noopener" }, f.name),
        this.canEdit && h("button.icon.link", { title: `Remove ${f.name}`, "aria-label": `Remove ${f.name}`, onclick: () => remove(f) }, "×")]),
      this.canEdit && [this.files.length > 0 && " · ",
        h("button.link", { onclick: () => input.click() }, this.files.length ? "Attach another" : "Attach the paper sheet (photo or PDF)…"), input],
    );
  }

  // -- saving ----------------------------------------------------------------

  changed(reason) {
    this.reasons.add(reason);
    this.status.textContent = "Unsaved…";
    this.scheduleSave();
  }

  flush() {
    if (!this.reasons.size) return this.queue;
    const reason = [...this.reasons].join(", ");
    this.reasons.clear();
    const body = { sheet: structuredClone(this.sheet), reason };
    // Chain saves so responses can't arrive out of order.
    this.queue = this.queue.then(async () => {
      this.status.textContent = "Saving…";
      try {
        const r = await api("PUT", `/api/characters/${this.id}`, body);
        this.derived = r.derived;
        this.log = r.log;
        // A level up changes what they can choose; new spells come back with what they do.
        const choices = JSON.stringify([r.spellcasting, Object.keys(r.spells)]);
        const redraw = choices !== JSON.stringify([this.spellcasting, Object.keys(this.spellInfo)]);
        this.spellInfo = r.spells;
        this.spellcasting = r.spellcasting;
        if (redraw && this.sections.spells) this.refresh("spells");
        this.updateDerived();
        this.refresh("log");
        this.status.textContent = "Saved";
      } catch (err) {
        toast(`Not saved: ${err.message}`, true);
        this.reload();
      }
    });
    return this.queue;
  }

  async action(method, url, body) {
    await this.flush();
    try {
      this.replaceWith(await api(method, url, body));
    } catch (err) {
      toast(err.message, true);
    }
  }

  async reload() {
    this.replaceWith(await api("GET", `/api/characters/${this.id}`));
  }

  replaceWith(data) {
    const fresh = new this.constructor(data);
    this.el.replaceWith(fresh.el);
  }

  data() {
    return {
      id: this.id, campaign: this.campaign, can_edit: this.canEdit, entity_id: this.entityId,
      copied_from: this.copiedFrom, sheet: this.sheet, derived: this.derived, spells: this.spellInfo,
      spellcasting: this.spellcasting, log: this.log,
      files: this.files, inventory: this.inventory, player: this.player, can_assign: this.canAssign,
    };
  }

  // What they carry, in the party's inventory: their things, then the party's unclaimed loot to claim from.
  // A change there can change what counts (equipping a shield), so the sheet's numbers are fetched again.
  carried() {
    return (this.inventoryView ||= new InventoryView(this.campaign.slug, {
      focus: this.inventory.holder,
      onChange: () => this.refetch(),
    }));
  }

  async refetch() {
    try {
      const r = await api("GET", `/api/characters/${this.id}`);
      this.derived = r.derived;
      this.inventory = r.inventory;
      this.updateDerived();
    } catch (err) {
      toast(err.message, true);
    }
  }

  async play() {
    await this.flush();
    const { PlayView, setMode } = await import("./play.js");
    setMode("play");
    this.el.replaceWith(new PlayView(this.data()).el);
  }

  updateDerived() {
    for (const el of this.el.querySelectorAll("[data-d]")) {
      const v = getPath(this.derived, el.dataset.d);
      // A computed number comes as {total, parts}: show the total, explain it on hover and click.
      const n = v && typeof v === "object" ? v.total : v;
      el.textContent = n === undefined ? "—" : el.dataset.fmt === "sign" ? sign(n) : n;
      el.title = v?.parts ? explain(v) : "";
      el.classList.toggle("explained", !!v?.parts);
      // Shown only when something changes it (an item raising or setting the score).
      if (el.dataset.unlessBase) el.hidden = !v?.parts || (v.parts.length === 1 && v.parts[0].label === "Base");
    }
    this.el.classList.toggle("no-spellcasting", this.derived.spell_save_dc === undefined);
    const bar = this.sections.hpbar;  // max HP is derived (CON, level), so the bar follows it
    bar?.body.replaceChildren(...[bar.build()].flat());
  }

  // -- building blocks -------------------------------------------------------

  field(path, { type = "text", label, placeholder, cls, min, max, rows, reason, after } = {}) {
    const v = getPath(this.sheet, path);
    let el;
    if (type === "textarea") el = h("textarea", { value: v ?? "", rows: rows || 4, placeholder });
    else if (type === "checkbox") el = h("input", { type, checked: !!v });
    else el = h("input", { type, value: v ?? "", placeholder, min, max, step: type === "number" ? 1 : undefined });
    if (cls) el.classList.add(...cls.split(" "));
    el.setAttribute("aria-label", label || placeholder || path);
    el.addEventListener("change", () => {
      const val = type === "checkbox" ? el.checked : type === "number" ? Math.trunc(Number(el.value) || 0) : el.value;
      setPath(this.sheet, path, val);
      this.changed(reason || `edited ${humanPath(path)}`);
      after?.();
    });
    return label ? h("label.field", h("span", label), el) : el;
  }

  derivedSpan(path, fmt = "sign", cls = "") {
    return h(`span.derived${cls ? "." + cls : ""}`, {
      dataset: { d: path, fmt },
      onclick: (e) => showParts(e.currentTarget, getPath(this.derived, path)),
    });
  }

  section(key, title, build, cls = "") {
    const body = h("div.card-body");
    this.sections[key] = { body, build };
    body.replaceChildren(...[build()].flat());
    return h(`section.card${cls ? "." + cls : ""}`, title && h("h2", title), body);
  }

  refresh(key) {
    const s = this.sections[key];
    if (!s) return;
    s.body.replaceChildren(...[s.build()].flat());
    if (!this.canEdit) this.lock(s.body);
    this.updateDerived();
  }

  // A table of editable rows with add/remove.
  rows(key, path, cols, blank, noun) {
    const items = getPath(this.sheet, path);
    const template = cols.map((c) => c.w || "1fr").join(" ") + " auto";
    return h("div.rows",
      items.length === 0 && h("p.empty", `No ${noun}s.`),
      items.map((_, i) => h("div.row", { style: `grid-template-columns:${template}` },
        // A column with no key edits the item itself (lists of plain strings).
        cols.map((c) => this.field(c.key ? `${path}.${i}.${c.key}` : `${path}.${i}`, { type: c.type, placeholder: c.label || noun, reason: `edited ${noun}` })),
        h("button.icon", {
          title: `Remove ${noun}`, "aria-label": `Remove ${noun}`,
          onclick: () => { items.splice(i, 1); this.changed(`removed ${noun}`); this.refresh(key); },
        }, "×"),
      )),
      h("button.add", {
        onclick: () => {
          items.push(structuredClone(blank));
          this.refresh(key);
          this.sections[key].body.querySelector(".row:last-of-type input")?.focus();
          this.changed(`added ${noun}`);
        },
      }, `+ Add ${noun}`),
    );
  }

  // Free-text tags (proficiencies, conditions) as removable chips.
  chips(key, path, { suggestions = [], placeholder = "Add…" } = {}) {
    const items = getPath(this.sheet, path);
    const add = (v) => {
      v = v.trim();
      if (!v || items.includes(v)) return;
      items.push(v);
      this.changed(`added ${v}`);
      this.refresh(key);
      this.sections[key].body.querySelector("input")?.focus();
    };
    const listId = `dl-${key}`;
    const input = h("input", {
      placeholder, list: suggestions.length ? listId : undefined, "aria-label": placeholder,
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); add(input.value); } },
      onchange: () => { if (suggestions.includes(input.value)) add(input.value); },
    });
    if (suggestions.length) input.setAttribute("list", listId);
    return h("div.chips",
      items.map((v, i) => h("span.chip", v,
        h("button", {
          title: `Remove ${v}`, "aria-label": `Remove ${v}`,
          onclick: () => { items.splice(i, 1); this.changed(`removed ${v}`); this.refresh(key); },
        }, "×"))),
      input,
      suggestions.length > 0 && h("datalist", { id: listId }, suggestions.filter((s) => !items.includes(s)).map((s) => h("option", { value: s }))),
    );
  }

  // -- layout ----------------------------------------------------------------

  render() {
    this.status = h("span.save-status", "Saved");
    return h("div.sheet",
      h("div.sheet-head",
        this.field("name", { cls: "name-input", reason: "renamed", placeholder: "Name" }),
        this.status,
        h("div.head-actions",
          h("button.primary.keep-enabled", { onclick: () => this.play() }, "Play view"),
          h("button.keep-enabled", { onclick: () => this.exportJson() }, "Export"),
          this.canEdit && h("button", { onclick: () => this.copyTo() }, "Copy to campaign…"),
          this.canEdit && h("button.danger", { onclick: () => this.remove() }, "Delete"),
        ),
      ),
      h("p.muted.small",
        "In ", h("a", { href: `#/campaigns/${this.campaign.slug}/party` }, this.campaign.name),
        " · ", h("a", { href: `#/campaigns/${this.campaign.slug}/entity/${this.entityId}` }, "world entry"),
        this.copiedFrom && [" · copied from ", this.copiedFrom.id
          ? h("a", { href: `#/characters/${this.copiedFrom.id}` }, `${this.copiedFrom.name} (${this.copiedFrom.campaign.name})`)
          : `${this.copiedFrom.name} (${this.copiedFrom.campaign.name})`]),
      this.playerEl,
      this.filesLine(),
      h("div.identity",
        this.field("species", { label: "Species" }),
        this.field("background", { label: "Background" }),
        this.field("alignment", { label: "Alignment" }),
        this.field("player", { label: "Player" }),
        h("label.field", h("span", "Nicknames"), h("input", {
          value: (this.sheet.nicknames || []).join(", "), placeholder: "Other names, comma-separated", "aria-label": "Nicknames",
          onchange: (e) => {
            this.sheet.nicknames = e.target.value.split(",").map((x) => x.trim()).filter(Boolean);
            this.changed("nicknames");
          } })),
        this.field("xp", { label: "XP", type: "number", min: 0 }),
      ),
      this.section("classes", "Classes", () => [
        this.rows("classes", "classes",
          [{ key: "name", label: "Class" }, { key: "subclass", label: "Subclass" }, { key: "level", label: "Lvl", type: "number", w: "4.5rem" }],
          { name: "", level: 1, subclass: "" }, "class"),
        h("p.muted", "Level ", this.derivedSpan("level", "plain"), " · Proficiency ", this.derivedSpan("proficiency_bonus")),
      ]),
      this.vitals(),
      h("div.sheet-grid",
        h("div.col",
          this.section("defense", "Defense & hit points", () => this.defense()),
          this.section("abilities", "Abilities", () => this.abilities()),
          this.section("saves", "Saving throws", () => this.saves()),
          this.section("skills", "Skills", () => this.skills()),
        ),
        h("div.col",
          this.section("resources", "Resources", () => this.resources()),
          this.section("attacks", "Attacks", () => this.attacks()),
          this.section("attack_options", "Attack options", () => this.attackOptions()),
          this.section("statuses", "Statuses", () => this.statuses()),
          this.section("bonuses", "Bonuses & effects", () => [
            h("p.muted.small", "Features and effects that add to a number. One that only counts during a status "
              + "(Rage's damage) names it. Items' bonuses are on the items."),
            this.bonuses("bonuses", "bonuses"),
          ]),
          this.section("spells", "Spells", () => this.spells(), "spells-card"),
        ),
        h("div.col",
          this.section("inventory", "Inventory", () => [
            h("p.muted.small", "What they carry is in the party's inventory, with what the party holds in common."
              + " An item's bonuses are what it does, shared by every one of it: ✦ marks those that do something."),
            this.carried().el,
          ]),
          this.section("features", "Features & traits", () => this.rows("features", "features",
            [{ key: null, label: "Feature or trait" }], "", "feature")),
          this.section("proficiencies", "Proficiencies & languages", () => this.chips("proficiencies", "proficiencies", { placeholder: "Add proficiency…" })),
          this.section("notes", "Notes", () => [
            this.field("personality", { type: "textarea", label: "Personality", rows: 3 }),
            this.field("notes", { type: "textarea", label: "Notes", rows: 6 }),
          ]),
          this.section("world", "In the world", () => (this.worldBox = h("div", h("p.muted", "Loading…")))),
          this.section("log", "History", () => h("ul.log", this.log.map((l) => h("li", h("time", l.created_at.replace("T", " ").slice(0, 16)), " ", l.reason)))),
        ),
      ),
    );
  }

  vitals() {
    const amount = h("input.hp-amount", { type: "number", min: 0, placeholder: "Amount", "aria-label": "HP amount" });
    const apply = (dir) => {
      const n = Math.trunc(Number(amount.value));
      if (!n) return amount.focus();
      this.action("POST", `/api/characters/${this.id}/hp`, { delta: dir * n });
    };
    amount.addEventListener("keydown", (e) => { if (e.key === "Enter") apply(-1); });
    const hp = this.sheet.hp;
    return h("section.card.vitals",
      h("div.hp-block",
        h("div.hp-numbers",
          this.field("hp.current", { type: "number", cls: "hp-current", label: "HP", reason: "hp", after: () => this.refresh("hpbar") }),
          h("span.slash", "/"),
          h("label.field", h("span", "Max"), this.derivedSpan("hp_max", "plain", "hp-max")),
          this.field("hp.temp", { type: "number", min: 0, label: "Temp", reason: "temp hp" }),
        ),
        this.section("hpbar", null, () => hpBar({ ...hp, max: this.derived.hp_max?.total ?? 0 }), "bare"),
        h("div.hp-controls", amount,
          h("button.danger", { onclick: () => apply(-1) }, "Damage"),
          h("button.ok", { onclick: () => apply(1) }, "Heal"),
        ),
      ),
      h("div.stats",
        stat("AC", this.derivedSpan("ac", "plain")),
        stat("Speed", this.derivedSpan("speed", "plain")),
        stat("Initiative", this.derivedSpan("initiative")),
        stat("Prof.", this.derivedSpan("proficiency_bonus")),
        stat("Passive Perc.", this.derivedSpan("passive_perception", "plain")),
        stat("Spell DC", this.derivedSpan("spell_save_dc", "plain"), "spell-only"),
        stat("Spell atk", this.derivedSpan("spell_attack"), "spell-only"),
      ),
      h("div.vitals-row",
        this.section("death", null, () => this.deathSaves(), "bare"),
        h("div.rest-buttons",
          h("button", { onclick: () => this.action("POST", `/api/characters/${this.id}/rest`, { long: false }) }, "Short rest"),
          h("button", { onclick: () => this.action("POST", `/api/characters/${this.id}/rest`, { long: true }) }, "Long rest"),
        ),
      ),
      h("div.conditions", h("span.label", "Conditions"),
        this.section("conditions", null, () => this.chips("conditions", "conditions", { suggestions: CONDITIONS, placeholder: "Add condition…" }), "bare")),
    );
  }

  // AC's formula, base speed, and the hit-dice part of max HP.
  defense() {
    const ac = this.sheet.ac;
    const maxDex = h("input", {
      type: "number", min: 0, value: ac.max_dex ?? "", placeholder: "none", "aria-label": "Highest DEX bonus",
      onchange: () => { ac.max_dex = maxDex.value === "" ? null : Math.trunc(Number(maxDex.value)); this.changed("AC"); },
    });
    return [
      h("div.identity.compact",
        this.field("ac.label", { label: "Armor", placeholder: "Unarmored", reason: "AC" }),
        this.field("ac.base", { type: "number", label: "Base AC", reason: "AC" }),
        h("label.field", h("span", "Max DEX"), maxDex),
      ),
      h("div.ac-abilities", h("span.muted.small", "Adds"),
        ABILITIES.map((a) => h("label.mini",
          h("input", { type: "checkbox", checked: ac.abilities.includes(a),
            onchange: (e) => this.toggleIn("ac.abilities", a, e.target.checked, "AC") }),
          a.toUpperCase()))),
      h("p.parts-line", "AC ", this.derivedSpan("ac", "plain"), " · ", h("span.muted.small", "shields and magic armor are item bonuses")),
      h("div.identity.compact",
        this.field("speed", { type: "number", label: "Base speed", reason: "speed" }),
        this.field("hp.base", { type: "number", label: "HP from hit dice", reason: "max hp" }),
      ),
      h("p.parts-line", "Max HP ", this.derivedSpan("hp_max", "plain"), h("span.muted.small", " · Constitution is added per level")),
    ];
  }

  attacks() {
    const items = this.sheet.attacks;
    const remove = (list, i, noun, key) => h("button.icon", { title: `Remove ${noun}`, "aria-label": `Remove ${noun}`,
      onclick: () => { list.splice(i, 1); this.changed(`removed ${noun}`); this.refresh(key); } }, "×");
    return h("div.rows",
      items.length === 0 && h("p.empty", "No attacks."),
      items.map((a, i) => h("div.attack",
        h("div.attack-top",
          this.field(`attacks.${i}.name`, { placeholder: "Attack", reason: "attack" }),
          h("span.attack-total", this.derivedSpan(`attacks.${i}.to_hit`), " · ", this.derivedSpan(`attacks.${i}.text`, "plain")),
          remove(items, i, "attack", "attacks"),
        ),
        h("div.attack-parts",
          h("select", { "aria-label": "Ability", value: a.ability,
            onchange: (e) => { a.ability = e.target.value; this.changed("attack ability"); } },
            Object.entries(ATTACK_ABILITIES).map(([v, l]) => h("option", { value: v }, l))),
          h("label.mini", h("input", { type: "checkbox", checked: a.proficient,
            onchange: (e) => { a.proficient = e.target.checked; this.changed("attack proficiency"); } }), "Prof"),
          h("label.mini", "Magic +", this.field(`attacks.${i}.bonus`, { type: "number", reason: "attack bonus" })),
          h("label.mini", "Hit +", this.field(`attacks.${i}.hit_bonus`, { type: "number", reason: "attack bonus" })),
          this.field(`attacks.${i}.range`, { placeholder: "Range", reason: "attack range" }),
        ),
        a.damage.map((d, j) => h("div.damage-part",
          this.field(`attacks.${i}.damage.${j}.dice`, { placeholder: "1d8", reason: "damage" }),
          h("label.mini", h("input", { type: "checkbox", checked: d.add_ability, title: "Adds the attack's ability modifier",
            onchange: (e) => { d.add_ability = e.target.checked; this.changed("damage"); } }), "+mod"),
          h("label.mini", "+", this.field(`attacks.${i}.damage.${j}.bonus`, { type: "number", reason: "damage" })),
          this.field(`attacks.${i}.damage.${j}.type`, { placeholder: "type", reason: "damage" }),
          this.field(`attacks.${i}.damage.${j}.situational`, { placeholder: "only when… (situational)", reason: "damage", cls: "situational" }),
          d.situational && h("select", { "aria-label": "Spends", title: "Resource used up when this damage is added", value: d.spends || "",
            onchange: (e) => { d.spends = e.target.value; this.changed("damage"); } },
            h("option", { value: "" }, "spends nothing"),
            [...new Set([...this.sheet.resources.map((r) => r.name), d.spends].filter(Boolean))]
              .map((name) => h("option", { value: name }, `spends ${name}`))),
          remove(a.damage, j, "damage", "attacks"),
        )),
        this.chips("attacks", `attacks.${i}.properties`, { placeholder: "Add property (finesse, reach…)" }),
        h("div.attack-bottom",
          h("button.add", { onclick: () => {
            a.damage.push({ dice: "", type: "", add_ability: a.damage.length === 0, bonus: 0 });
            this.changed("added damage"); this.refresh("attacks");
          } }, "+ damage"),
          this.field(`attacks.${i}.notes`, { placeholder: "Notes (what else it does)", reason: "attack notes" }),
        ),
      )),
      h("button.add", { onclick: () => {
        items.push({ name: "", ability: "str", proficient: true, bonus: 0, hit_bonus: 0, range: "", properties: [], notes: "",
          damage: [{ dice: "", type: "", add_ability: true, bonus: 0 }] });
        this.refresh("attacks");
        this.sections.attacks.body.querySelector(".attack:last-of-type input")?.focus();
        this.changed("added attack");
      } }, "+ Add attack"),
    );
  }

  // Bonuses at `path`, shown in section `key`. Items' bonuses are on what the item is (inventory.js).
  bonuses(key, path) {
    const list = getPath(this.sheet, path);
    return h("div.rows.bonuses",
      list.map((b, i) => h("div.row.bonus", { style: "grid-template-columns:auto 1fr 1fr 5rem 7rem auto" },
        h("input", { type: "checkbox", checked: b.active, title: "On", "aria-label": `${b.source || "bonus"} on`,
          onchange: (e) => { b.active = e.target.checked; this.changed(`${b.source || "bonus"} ${b.active ? "on" : "off"}`); } }),
        this.field(`${path}.${i}.source`, { placeholder: "Source", reason: "bonus" }),
        h("select", { "aria-label": "Applies to", value: b.target,
          onchange: (e) => { b.target = e.target.value; this.changed("bonus"); } },
          BONUS_TARGETS.map(([group, opts]) => h("optgroup", { label: group },
            opts.map(([v, l]) => h("option", { value: v }, l))))),
        h("input", { value: b.amount, placeholder: "+1, prof, level…", "aria-label": "Amount",
          title: "A number, or prof, half_prof, level, an ability (cha), or e.g. 2*level",
          onchange: (e) => {
            const v = e.target.value.trim();
            b.amount = /^[+-]?\d+$/.test(v) ? Number(v) : v;
            this.changed("bonus");
          } }),
        h("select", { "aria-label": "During", title: "Counts only while this status is on", value: b.during || "",
          onchange: (e) => { b.during = e.target.value; this.changed("bonus"); } },
          h("option", { value: "" }, "always"),
          [...new Set([...this.sheet.statuses.map((st) => st.name), b.during].filter(Boolean))]
            .map((name) => h("option", { value: name }, `during ${name}`))),
        h("button.icon", { title: "Remove bonus", "aria-label": "Remove bonus",
          onclick: () => { list.splice(i, 1); this.changed("removed bonus"); this.refresh(key); } }, "×"),
      )),
      h("button.add", { onclick: () => {
        list.push({ target: "ac", amount: 1, source: "", active: true, during: "" });
        this.changed("added bonus"); this.refresh(key);
      } }, "+ Add bonus"),
    );
  }

  // Things switched on and off in play. A bonus can count only during one; switching one on can spend a resource.
  statuses() {
    const list = this.sheet.statuses;
    return h("div.rows",
      list.length === 0 && h("p.empty", "Rage, Concentration, Bless… switched on in play."),
      list.length > 0 && h("p.muted.small", "Rounds: how long it lasts (Rage, Bless: 10), shown in combat; 0 if open-ended."),
      list.map((st, i) => h("div.row.status-row", { style: "grid-template-columns:auto 1fr 1fr 8rem 4.5rem auto" },
        h("input", { type: "checkbox", checked: st.active, title: "On now", "aria-label": `${st.name || "status"} on`,
          onchange: (e) => { st.active = e.target.checked; this.changed(`${st.name || "status"} ${st.active ? "on" : "off"}`); } }),
        this.field(`statuses.${i}.name`, { placeholder: "Status", reason: "status", after: () => this.refresh("bonuses") }),
        this.field(`statuses.${i}.note`, { placeholder: "On what (the spell…)", reason: "status" }),
        h("select", { "aria-label": "Spends", title: "Resource spent when it's switched on", value: st.resource || "",
          onchange: (e) => { st.resource = e.target.value; this.changed("status"); } },
          h("option", { value: "" }, "spends nothing"),
          [...new Set([...this.sheet.resources.map((r) => r.name), st.resource].filter(Boolean))]
            .map((name) => h("option", { value: name }, `spends ${name}`))),
        this.field(`statuses.${i}.duration`, { type: "number", min: 0, placeholder: "rounds", label: undefined, reason: "status duration",
          cls: "status-rounds" }),
        h("button.icon", { title: "Remove status", "aria-label": "Remove status",
          onclick: () => { list.splice(i, 1); this.changed("removed status"); this.refresh("statuses"); this.refresh("bonuses"); } }, "×"),
      )),
      h("button.add", { onclick: () => {
        list.push({ name: "", active: false, note: "", resource: "" });
        this.refresh("statuses");
        this.sections.statuses.body.querySelector(".status-row:last-of-type input:not([type=checkbox])")?.focus();
        this.changed("added status");
      } }, "+ Add status"),
    );
  }

  // Choices made before an attack roll. The Play view offers each on the attacks it applies to.
  attackOptions() {
    const list = this.sheet.attack_options;
    const add = (preset) => {
      list.push({ name: "", applies_to: [], advantage: "", to_hit: 0, damage: 0, note: "", ...preset });
      this.refresh("attack_options");
      if (!preset.name) this.sections.attack_options.body.querySelector(".option:last-of-type input")?.focus();
      this.changed(`added ${preset.name || "attack option"}`);
    };
    const presets = h("select", { "aria-label": "Add an attack option", onchange: (e) => {
      const p = ATTACK_OPTION_PRESETS[e.target.value];
      e.target.value = "";
      if (p) add(p);
    } }, h("option", { value: "" }, "+ Add an attack option…"),
      Object.keys(ATTACK_OPTION_PRESETS).map((k) => h("option", { value: k }, k)));
    return h("div.rows",
      list.length === 0 && h("p.empty", "Reckless Attack, Great Weapon Master… chosen when attacking."),
      list.map((o, i) => h("div.option",
        h("div.option-top",
          this.field(`attack_options.${i}.name`, { placeholder: "Option", reason: "attack option" }),
          h("select", { "aria-label": "Advantage", value: o.advantage,
            onchange: (e) => { o.advantage = e.target.value; this.changed("attack option"); } },
            h("option", { value: "" }, "no advantage"), h("option", { value: "advantage" }, "advantage"),
            h("option", { value: "disadvantage" }, "disadvantage")),
          h("button.icon", { title: "Remove", "aria-label": "Remove attack option",
            onclick: () => { list.splice(i, 1); this.changed("removed attack option"); this.refresh("attack_options"); } }, "×"),
        ),
        h("div.attack-parts",
          h("label.mini", "Hit", this.field(`attack_options.${i}.to_hit`, { reason: "attack option", cls: "amount" })),
          h("label.mini", "Damage", this.field(`attack_options.${i}.damage`, { reason: "attack option", cls: "amount" })),
        ),
        this.field(`attack_options.${i}.note`, { placeholder: "Reminder when chosen (what it costs)", reason: "attack option" }),
        h("div.option-applies", h("span.muted.small", "Applies to"),
          this.chips("attack_options", `attack_options.${i}.applies_to`, {
            suggestions: ["melee", "ranged", "weapon", "spell", ...ABILITIES, "heavy", "finesse", "light", "thrown"],
            placeholder: "every attack; or str, melee, heavy…",
          })),
      )),
      presets,
    );
  }

  deathSaves() {
    const box = (kind) => h("div.death",
      h("span.label", kind === "successes" ? "Death saves ✓" : "✗"),
      [0, 1, 2].map((i) => h("input", {
        type: "checkbox", checked: i < this.sheet.death_saves[kind], "aria-label": `${kind} ${i + 1}`,
        onchange: (e) => {
          this.sheet.death_saves[kind] = e.target.checked ? i + 1 : i;
          this.changed("death saves");
          this.refresh("death");
        },
      })));
    return h("div.death-saves", box("successes"), box("failures"));
  }

  abilities() {
    return h("div.abilities", ABILITIES.map((a) => h("div.ability",
      h("span.ability-name", { title: ABILITY_NAMES[a] }, a.toUpperCase()),
      this.derivedSpan(`modifiers.${a}`, "sign", "ability-mod"),
      this.field(`abilities.${a}`, { type: "number", min: 1, max: 30, cls: "ability-score", label: undefined, reason: `${a.toUpperCase()} score` }),
      unlessBase(this.derivedSpan(`scores.${a}`, "plain", "ability-effective")),
    )));
  }

  toggleIn(listPath, value, on, reason) {
    const list = getPath(this.sheet, listPath);
    const i = list.indexOf(value);
    if (on && i < 0) list.push(value);
    if (!on && i >= 0) list.splice(i, 1);
    this.changed(reason);
  }

  saves() {
    return h("ul.checklist", ABILITIES.map((a) => h("li",
      h("label",
        h("input", { type: "checkbox", checked: this.sheet.save_proficiencies.includes(a),
          onchange: (e) => this.toggleIn("save_proficiencies", a, e.target.checked, `${a} save proficiency`) }),
        ABILITY_NAMES[a]),
      this.derivedSpan(`saves.${a}`),
    )));
  }

  skills() {
    return h("ul.checklist.skills",
      h("li.legend", h("span", "Prof · Exp"), h("span")),
      Object.entries(SKILLS).map(([skill, ab]) => h("li",
        h("span.skill-boxes",
          h("input", { type: "checkbox", title: "Proficient", "aria-label": `${skill} proficient`, checked: this.sheet.skill_proficiencies.includes(skill),
            onchange: (e) => this.toggleIn("skill_proficiencies", skill, e.target.checked, `${skill} proficiency`) }),
          h("input", { type: "checkbox", title: "Expertise", "aria-label": `${skill} expertise`, checked: this.sheet.skill_expertise.includes(skill),
            onchange: (e) => this.toggleIn("skill_expertise", skill, e.target.checked, `${skill} expertise`) }),
        ),
        h("span.skill-name", skill, h("small", ` (${ab})`)),
        this.derivedSpan(`skills.${skill}`),
      )));
  }

  resources() {
    const items = this.sheet.resources;
    return h("div.rows",
      items.length === 0 && h("p.empty", "Spell slots, hit dice, ki, rages, item charges…"),
      items.map((r, i) => {
        const setUsed = (used) => {
          r.used = Math.max(0, Math.min(r.max, used));
          this.changed(`${r.name || "resource"} ${r.max - r.used}/${r.max}`);
          this.refresh("resources");
        };
        // Pips show what's left: filled = available. Clicking a pip spends or restores up to it.
        const pips = r.max <= 12
          ? h("div.pips", Array.from({ length: r.max }, (_, p) => h("button.pip", {
              className: `pip${p < r.max - r.used ? " full" : ""}`, title: `${r.max - r.used}/${r.max} left`,
              "aria-label": `${r.name} ${p + 1}`,
              onclick: () => setUsed(p < r.max - r.used ? r.max - p : r.max - p - 1),
            })))
          : h("div.counter",
              h("button.icon", { onclick: () => setUsed(r.used + 1), "aria-label": "Spend one" }, "−"),
              h("span", `${r.max - r.used}/${r.max}`),
              h("button.icon", { onclick: () => setUsed(r.used - 1), "aria-label": "Restore one" }, "+"));
        return h("div.resource",
          h("div.resource-top",
            this.field(`resources.${i}.name`, { placeholder: "Name", reason: "resource" }),
            h("button.icon", { title: "Remove", "aria-label": "Remove resource",
              onclick: () => { items.splice(i, 1); this.changed("removed resource"); this.refresh("resources"); } }, "×"),
          ),
          h("div.resource-bottom",
            pips,
            h("label.mini", "max", this.field(`resources.${i}.max`, { type: "number", min: 0, reason: "resource max", after: () => { r.used = Math.min(r.used, r.max); this.refresh("resources"); } })),
            h("select", {
              "aria-label": "Recharge", value: r.recharge,
              onchange: (e) => { r.recharge = e.target.value; this.changed("resource recharge"); },
            }, RECHARGE.map((v) => h("option", { value: v }, v || "manual"))),
          ),
        );
      }),
      h("button.add", { onclick: () => { items.push({ name: "", max: 1, used: 0, recharge: "long rest" }); this.refresh("resources"); this.changed("added resource"); } }, "+ Add resource"),
    );
  }

  // A spell on the sheet with what the catalog says it is: {level, school, description…} and theirs on top.
  spellOf(sp) {
    return { level: 0, ...(this.spellInfo[sp.name] || {}), ...sp };
  }

  // Their spells by level, named from the campaign's catalog: chosen off their classes' lists, with what's
  // theirs about each (prepared, where it's from, what it spends, notes).
  spells() {
    const items = this.sheet.spells;
    const level = (sp) => this.spellInfo[sp.name]?.level ?? 0;
    const order = items.map((s, i) => [s, i]).sort((a, b) => level(a[0]) - level(b[0]) || a[0].name.localeCompare(b[0].name));
    const out = [h("div.identity.compact",
      h("label.field", h("span", "Casting ability"),
        h("select", {
          value: this.sheet.spellcasting_ability,
          onchange: (e) => { this.sheet.spellcasting_ability = e.target.value; this.changed("spellcasting ability"); },
        }, h("option", { value: "" }, "none"), ABILITIES.map((a) => h("option", { value: a }, ABILITY_NAMES[a])))),
    )];
    const infoOf = (sp) => this.spellInfo[sp.name];
    out.push(h("div.casting-list", this.spellcasting.map((c) => h("div.casting",
      h("div", h("strong", c.class), h("div.muted.small", [castingLine(c), ...tally(c, items, infoOf)].join(" · "))),
      h("button.choose", { onclick: () => choose(this, c) }, "Choose spells…"))),
      h("button.add", { onclick: () => choose(this, null) },
        this.spellcasting.length ? "+ A spell from elsewhere (feat, item…)" : "+ Choose spells")));
    let shown = -1;
    for (const [s, i] of order) {
      if (level(s) !== shown) {
        shown = level(s);
        out.push(h("h3", shown === 0 ? "Cantrips" : `Level ${shown}`));
      }
      const open = this.openSpells.has(s);
      const info = infoOf(s);
      const tags = info ? [info.concentration && "C", info.ritual && "R"].filter(Boolean).join(" ") : "";
      out.push(h("div.row.spell",
        h("input", { type: "checkbox", checked: s.prepared, title: "Prepared", "aria-label": `${s.name} prepared`,
          onchange: (e) => { s.prepared = e.target.checked; this.changed(`${s.name} prepared`); this.refresh("spells"); } }),
        h("span.spell-name", s.name, tags && h("small.spell-tags", ` ${tags}`),
          s.source && h("small.muted", ` · ${s.source}`), !info && h("small.muted", " · not in the catalog")),
        h("button.icon.keep-enabled", { title: open ? "Hide details" : "Details", "aria-expanded": String(open),
          "aria-label": `${s.name} details`,
          onclick: () => { open ? this.openSpells.delete(s) : this.openSpells.add(s); this.refresh("spells"); } }, open ? "▴" : "▾"),
        h("button.icon", { title: "Remove", "aria-label": `Remove ${s.name}`,
          onclick: () => { items.splice(i, 1); this.changed(`removed ${s.name}`); this.refresh("spells"); } }, "×"),
      ));
      if (open) out.push(this.spellDetails(i));
    }
    if (!items.length) out.push(h("p.empty", "No spells yet."));
    return out;
  }

  // What a spell is, as the campaign's catalog says, and what's theirs about it, opened under its row.
  spellDetails(i) {
    const sp = this.sheet.spells[i];
    const info = this.spellInfo[sp.name];
    const f = (key, label, opts = {}) => this.field(`spells.${i}.${key}`, { label, reason: `${sp.name} ${key}`, ...opts });
    return h("div.spell-details",
      info && h("p.muted.small", kindLine(info)),
      info && factList(info),
      info?.description && h("div.spell-text", renderMarkdown(info.description)),
      h("div.spell-detail-grid",
        f("source", "From", { placeholder: "their class" }), f("spends", "Spends", { placeholder: "a slot" })),
      f("notes", "Notes", { type: "textarea", rows: 2 }),
      h("button.link.keep-enabled", { onclick: () => this.editSpell(sp.name) },
        info ? "What this spell says, in this campaign…" : "Say what this spell is…"));
  }

  // The catalog's spell, to read in full and (with the right) change for the campaign.
  async editSpell(name) {
    const slug = this.campaign.slug;
    let entry = null;
    try {
      entry = await api("GET", `/api/campaigns/${slug}/spells/${enc(name)}`);
    } catch {
      // Not in the catalog: say what it is.
    }
    spellForm(slug, entry, async () => {
      await this.flush();
      this.reload();
    }, entry ? {} : { name });
  }

  async exportJson() {
    const file = await api("GET", `/api/characters/${this.id}/export`);  // the sheet, and what they carry
    const blob = new Blob([JSON.stringify(file, null, 2)], { type: "application/json" });
    const a = h("a", { href: URL.createObjectURL(blob), download: `${this.sheet.name}.json` });
    a.click();
    URL.revokeObjectURL(a.href);
  }

  async remove() {
    if (!confirm(`Delete ${this.sheet.name}? This can't be undone.`)) return;
    await api("DELETE", `/api/characters/${this.id}`);
    location.hash = `#/campaigns/${this.campaign.slug}/party`;
  }
}

// A derived number shown only when something changes it from the sheet's own value.
function unlessBase(el) {
  el.dataset.unlessBase = "1";
  return el;
}

// "STR +4 · Proficiency +3" for a {total, parts} number.
function explain(v) {
  return v.parts.map((p) => `${p.label} ${p.label === "Base" || p.label === "Hit dice" ? p.value : sign(p.value)}`).join(" · ");
}

// A small popover with a number's parts, by the element clicked.
function showParts(el, v) {
  document.querySelector(".parts-pop")?.remove();
  if (!v?.parts) return;
  const pop = h("div.parts-pop", { role: "tooltip" },
    v.parts.map((p) => h("div", h("span", p.label), h("b", p.label === "Base" || p.label === "Hit dice" ? p.value : sign(p.value)))),
    h("div.parts-total", h("span", "Total"), h("b", el.textContent)));
  document.body.append(pop);
  const r = el.getBoundingClientRect();
  pop.style.left = `${Math.max(8, Math.min(window.scrollX + r.left, window.scrollX + innerWidth - pop.offsetWidth - 8))}px`;
  pop.style.top = `${window.scrollY + r.bottom + 4}px`;
  setTimeout(() => document.addEventListener("click", () => pop.remove(), { once: true }));
}

function stat(label, valueEl, cls = "") {
  return h(`div.stat${cls ? "." + cls : ""}`, h("span.stat-label", label), valueEl);
}

function humanPath(path) {
  return path.replace(/\.\d+\./g, " ").replace(/\./g, " ");
}

// A character whose sheet is kept outside the app: who they are, who plays them, where their sheet is,
// what they carry in the party's inventory, and the ways to read their sheet in (what they carry stays).
async function memberView(data) {
  const base = `/api/characters/${data.id}`;
  const slug = data.campaign.slug;
  const change = async (body) => {
    try {
      await api("PATCH", base, body);
      rerender(data.id);
    } catch (err) {
      toast(err.message, true);
    }
  };
  const name = h("input.member-name", { value: data.name, "aria-label": "Name", disabled: !data.can_edit,
    onchange: (e) => e.target.value.trim() && change({ name: e.target.value.trim() }) });
  const url = h("input", { type: "url", value: data.sheet_url || "", placeholder: "Link to their sheet, e.g. on D&D Beyond",
    "aria-label": "Link to their sheet", disabled: !data.can_edit, onchange: (e) => change({ sheet_url: e.target.value.trim() }) });
  const inventory = new InventoryView(slug, { focus: data.inventory.holder });
  const canReadIn = data.can_edit || !data.owned;
  const page = h("section.page.member");
  // Scans being read into this character carry on in the background; they show here until done.
  const jobsBox = h("div");
  let jobs = null;
  const scanJobs = async (initial) => {
    const { jobList } = await import("./campaigns.js");
    jobs ||= jobList({ slug }, "scan", initial, page, {
      anyone: true, only: (job) => job.character === data.id,
      title: (job) => `Reading ${job.name}`, result: () => h("span"), onFinish: () => rerender(data.id),
    });
    jobsBox.replaceChildren(jobs.el);
    return jobs;
  };
  if (canReadIn) {
    const running = (await api("GET", `/api/campaigns/${slug}/jobs?kind=scan`))
      .filter((j) => j.character === data.id && j.state !== "done" && j.state !== "cancelled");
    if (running.length) await scanJobs(running);
  }
  const scan = async (file) => {
    const fd = new FormData();
    fd.append("file", file);
    fd.append("character", data.id);
    const r = await api("POST", `/api/campaigns/${slug}/characters/from-scan`, fd);
    (await scanJobs([])).watch({ id: r.job });
  };
  page.append(
    h("p", h("a", { href: `#/campaigns/${slug}/party` }, `← ${data.campaign.name}`)),
    h("div.member-head", name,
      data.sheet_url && h("a.button", { href: data.sheet_url, target: "_blank", rel: "noopener" }, `${sheetPlace(data.sheet_url)} ↗`)),
    playerLine(data),
    h("p.muted", "Their sheet is kept outside the app, so it's not here: what they carry is, in the party's inventory.",
      data.owned ? "" : " Nobody here plays them, so anyone in the campaign can look after what they carry."),
    data.can_edit && h("label.field", h("span", "Where their sheet is"), url),
    canReadIn && h("section.card.read-in",
      h("h2", "Import their sheet"),
      h("p.muted.small", `Bring ${data.name}'s sheet into the app. What the party's inventory has for them stays; `
        + "if it has nothing yet, what the sheet says they carry comes in."),
      jobsBox,
      importOptions({ character: data }, { scan, extra: [data.can_edit && blankOption(data)] })),
    inventory.el,
    h("p.small", h("a", { href: `#/campaigns/${slug}/entity/${data.entity_id}` }, "In the world")),
    data.can_edit && h("div.actions",
      h("button.danger", { onclick: async () => {
        if (!confirm(`Remove ${data.name}? What they carry goes back to the party's things.`)) return;
        await api("DELETE", base);
        location.hash = `#/campaigns/${slug}/party`;
      } }, "Remove")),
  );
  return page;
}

// -- D&D Beyond -----------------------------------------------------------------------
// A sheet on D&D Beyond can be mirrored here (dndbeyond.py): read when it's public there, or from
// its data pasted by someone who can see it. D&D Beyond stays its source: a refresh replaces the
// sheet here. What they carry stays the party inventory's; the differences are offered to bring in.

const ddbId = (url) => /dndbeyond\.com\/(?:[^?#]*\/)?characters?\/(\d+)/.exec(url || "")?.[1] || null;
const ddbData = (id) => `https://character-service.dndbeyond.com/character/v5/character/${id}`;

async function rerender(id) {
  document.getElementById("view").replaceChildren(await sheetView(id));
}

// Read it from D&D Beyond: fetched by the server if it's public, else pasted from the browser.
async function readDndBeyond(data, body) {
  try {
    await api("POST", `/api/characters/${data.id}/dndbeyond`, body);
    rerender(data.id);
    return true;
  } catch (err) {
    toast(err.message, true);
    return false;
  }
}

function pasteBox(data) {
  const id = ddbId(data.sheet_url);
  const box = h("textarea", { rows: 4, placeholder: "Paste everything the page shows, from { to }", "aria-label": "D&D Beyond data" });
  return h("details.ddb-paste",
    h("summary.small", "Not public on D&D Beyond? Paste its data"),
    h("p.small.muted", "Someone who can see the character on D&D Beyond (signed in there) opens ",
      id ? h("a", { href: ddbData(id), target: "_blank", rel: "noopener" }, "its data") : "its data link",
      ", selects all, copies and pastes it here. Nothing is signed in from the app."),
    box,
    h("button", { onclick: () => box.value.trim() && readDndBeyond(data, { data: box.value }) }, "Read pasted data"));
}

// Above a mirrored sheet: where it's from, refreshing it, and how what it carries differs from here.
function mirrorPanel(data) {
  const when = data.synced_at ? new Date(data.synced_at).toLocaleString() : "";
  const diff = data.dndbeyond?.differences || { missing: [], extra: [], coin: {} };
  const picks = new Set(diff.missing.map((m) => m.index));
  const bring = async (body) => {
    try {
      await api("POST", `/api/characters/${data.id}/dndbeyond/bring`, body);
      rerender(data.id);
    } catch (err) {
      toast(err.message, true);
    }
  };
  const coins = Object.entries(diff.coin);
  const editable = data.can_edit || !data.owned;
  return h("section.ddb-mirror",
    h("p.small",
      h("strong", "From D&D Beyond"), when && ` · read ${when}`, ". Its numbers are D&D Beyond's: changes here are replaced when it's read again. ",
      data.sheet_url && h("a", { href: data.sheet_url, target: "_blank", rel: "noopener" }, "Open on D&D Beyond ↗")),
    editable && h("div.actions",
      h("button", { onclick: (e) => { const b = e.currentTarget; busy(b, true); readDndBeyond(data, {}).finally(() => busy(b, false)); } }, "Read it again"),
      h("button", { onclick: async () => {
        if (!confirm("Keep this sheet here from now on? It stops being read from D&D Beyond, and edits here are the sheet.")) return;
        await api("DELETE", `/api/characters/${data.id}/dndbeyond`);
        rerender(data.id);
      } }, "Keep it here instead")),
    editable && pasteBox(data),
    (diff.missing.length > 0 || coins.length > 0) && h("div.ddb-diff",
      h("p.small", "D&D Beyond says they carry things the party's inventory doesn't:"),
      diff.missing.length > 0 && h("ul.ddb-missing", diff.missing.map((m) => h("li", h("label.mini",
        h("input", { type: "checkbox", checked: true, disabled: !editable,
          onchange: (e) => (e.target.checked ? picks.add(m.index) : picks.delete(m.index)) }),
        m.qty !== 1 ? `${m.name} ×${m.qty}` : m.name)))),
      coins.length > 0 && h("p.small", "Coin on D&D Beyond: ", coins.map(([c, v]) => `${v.dndbeyond} ${c} (here ${v.here})`).join(", ")),
      editable && h("div.actions",
        diff.missing.length > 0 && h("button", { onclick: () => bring({ items: [...picks] }) }, "Add the ticked ones to what they carry"),
        coins.length > 0 && h("button", { onclick: () => bring({ coin: true }) }, "Use D&D Beyond's coin"))),
    diff.extra.length > 0 && h("p.small.muted", "In the party's inventory but not on D&D Beyond: ",
      diff.extra.map((x) => (x.qty !== 1 ? `${x.name} ×${x.qty}` : x.name)).join(", ")),
    data.dndbeyond?.not_read?.length > 0 && h("details.small", h("summary.muted", "Not read from D&D Beyond"),
      h("ul", data.dndbeyond.not_read.map((n) => h("li", n)))));
}
