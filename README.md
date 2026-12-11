# campaign

A D&D campaign assistant that:

1. **Answers questions from your reference material**: stat blocks, rewards,
   quest goals, room contents. It searches the module PDF and your notes and
   cites the page.
2. **Remembers the campaign.** Session transcripts (or audio recordings) and
   things you tell it in chat update a record of NPCs, quests, locations,
   items and a session-by-session journal.
3. **Keeps character sheets** if you want it to. They're optional, and they
   track HP, resources, inventory and spells, with a change log.

It supports both DM and player campaigns. In a **player** campaign the
assistant can't see module text, and it can't see anything the party hasn't
discovered, so it won't spoil the adventure.

## Setup

```bash
uv sync                      # add `--extra audio` for local speech-to-text
export ANTHROPIC_API_KEY=... # or `ant auth login`
```

Deployed, the app has no key: it signs in as its Kubernetes ServiceAccount
(workload identity federation, `docs/deploy.md`). Either way everyone's use
goes on one workspace, so give it a monthly spending limit in the Anthropic
Console. When the limit is reached, the app says so in plain
words instead of showing an API error: a banner over every page ("Claude is
paused", since when, and that raising the limit or waiting for it to reset
brings it back), the same message in the chat and on jobs. Nothing fails
for good: a session ingest or sheet scan waits and tries again in half an
hour, without spending one of its attempts, and the digest stops asking and
looks again every half hour. The first call that goes through clears it
(`budget.py`).

### Where your data lives

Everything is stored in one data directory **outside the code checkout**, so
pulling, switching branches, reinstalling or re-cloning never touches it:

```
~/.local/share/campaign/        (or $CAMPAIGN_HOME)
  campaign.db                   campaigns, sources, digests, state, characters
  blobs/ab/ab12…                every uploaded original, named by its SHA-256
  backups/                      a database snapshot before every schema upgrade,
                                and one every night (the last seven, gzipped)
```

- **Originals are kept.** Each upload is stored once by content hash and can
  be downloaded again from the web UI. When the chunker improves,
  `campaign reindex` rebuilds chunks from the originals. The web server does
  this at startup too. Neither makes any API calls.
- **One schema, no migration history.** The schema is `SCHEMA` in `db.py`,
  versioned with `PRAGMA user_version`. A new database is made from it. While
  this is a prototype, a schema change edits `SCHEMA` and bumps the version;
  when the deployed data is worth keeping, a one-off step for the version
  before goes in `UPGRADES` (it runs after a snapshot to `backups/`) and is
  deleted once it has run. A database at any other version is refused.
- **Nightly snapshots.** While the server runs it takes a consistent,
  gzipped copy of the database once a day and keeps the last seven
  (`backups.py`). The Admin page downloads the newest, and with
  `CAMPAIGN_BACKUP_TOKEN` set a job can fetch it from `/backups/latest` to
  keep a copy off the server (docs/deploy.md).
- `campaign info` and the Campaigns page show where the data is.

## Web UI

```bash
uv run campaign web            # http://127.0.0.1:8765
```

- **Characters**: the full sheet, editable in place and saved automatically.
  It has ability scores with live modifiers, save and skill proficiency
  checkboxes, and HP with damage and heal buttons (damage comes off temp HP
  first). Resources like spell slots and hit dice are clickable pips. It
  also covers attacks, spells (below), what they carry and their coin
  (in the party's inventory, below), conditions,
  death saves, short and long rests, export to JSON, and a change history.
- **Play view**: the same sheet laid out for a phone at the table, and what
  a sheet opens in (the ✎ button switches to the full editor, and the
  choice is remembered on that device). HP, AC, initiative and conditions
  stay pinned at the top; tabs along the bottom hold Main (abilities,
  attacks, resources, saves, rests), Skills, Spells (slots shown with their
  level), Gear and Notes. Damage, healing and coin go in on a keypad, so the
  phone's keyboard doesn't cover the sheet; resources, death saves and
  conditions are taps. Rolls take over the screen. Tapping a check or
  save rolls it, showing the advantage and disadvantage results too.
  Tapping an attack first asks what's chosen: advantage, the attack
  options that apply to it (Reckless Attack, Great Weapon Master) and
  statuses that change it (Rage). Then it rolls to hit, showing both dice
  with advantage and any reminder an option carries. On a hit it rolls
  damage, doubling dice on a crit, with situational damage to add if it
  applies. "Attack again" keeps the choices for a second swing.
  **Start combat** switches Main to a layout for the fight, which decides
  nothing:
  - a round tally with **Next turn**;
  - **Grapple** and **Shove** (also outside combat) roll Athletics, and a
    grapple shows **Grappling** until it's released;
  - statuses, attacks and resources first, with how long each status has
    run ("Rage · round 3 of 10"). A status stays on until it's ended.

  **End** switches back. The round is kept on that device, so a
  reload mid-fight carries on.
  Rolls show their sums one line per part: the die, then each modifier
  (STR, proficiency, Magic, Rage), then the total.
  Every change made to the sheet in the Play view (HP, pips, statuses,
  rests) shows an **Undo** on its toast; what they carry changes in the
  party's inventory, which keeps its own history. The 🎲 button opens a dice tray: tap dice to build an expression or
  type one (`8d6 fire`, `2d20kh1+5` for advantage, `4d6kh3` for a stat),
  with Adv/Dis toggles. Every roll is remembered on that device, per
  character (the latest 100): the tray shows the recent ones, the Notes
  tab the rest. The screen stays on while it's open. On a phone it can be installed as
  an app (Chrome offers it, and the campaign page shows an Install
  button when it can). Installed, it opens without the browser's bars; in
  a browser tab, the sheet's full-screen button hides them. Either way the
  site's top bar gives way to a ‹ back to the party.
- **Campaigns**: the app opens on the campaign you were in last on that
  device, named in the top bar; tapping the name goes to your campaigns
  (each with your characters in it) to switch, or to create a DM or
  player campaign. A campaign's header has a
  search box that finds any person, monster, place or thing by name as you
  type (**/** or **Ctrl-K** from anywhere). Then the tabs:
  - **Ask**: chat with the campaign assistant. Answers stream in as
    they're written, with the lookups it makes folded into one line
    above them. Answers are Markdown, rendered as it arrives (headings,
    lists, tables; the book's read-aloud text as a boxed quote); a stat
    block comes as a card laid out like the books', and dice in any answer
    or stat block ("3d8+5", "+8 to hit") are buttons that roll. What each
    answer cost is folded away under it (ⓘ): tokens, lookups, seconds and
    dollars, with the breakdown into cached and uncached input on hover.
    The tab opens ready for a new question, under where things stand:
    the last session, the quests the party has taken up, the party with their HP, and
    the fights ready to run. Conversations are kept (per
    person): the latest few are listed under the suggestions, the rest
    behind "All N conversations" (an encounter made in one is kept if
    it's deleted), and each has its own link, so a reload or going back
    keeps your place. In a player campaign it only knows
    what the party knows. With editor
    access it can also record what you tell it happened. What it writes
    (names, notes, facts, journal entries) reads as the thing itself, with
    the right spelling and name: why something changed goes in the
    change's reason, in the log, never into the record.
  - **Encounters** (the DM's alone): every fight the assistant has put together for you,
    saved apart from the conversation it came from, with its difficulty
    and how it stands. **Open at the table** opens the fight's page,
    which is a reference first:
    - every kind of creature in the fight is one line (how many, AC, HP,
      speed, CR) that opens to its stat block and the book text it was
      read from. One opens at a time, folding the one before, so the rest
      stay a glance away; **Open all** lays them all out to read side by
      side. A last line holds the conditions' rules as the SRD words them;
    - beside it on a laptop, or on a phone a tab away (**Stat blocks** /
      **Turn order**), the DM can track the fight if they want to:
      **Track turns** sets initiative (the monsters' rolled, one roll per
      kind of creature, and the party's typed in; anyone else can be added);
    - the turn order, with **Next turn**, **Back** and the round. Each
      combatant is one line (initiative, name, AC, HP, conditions,
      legendary ticks) that opens to its controls on its turn or when
      tapped; monsters of one kind on one count are one block and one
      turn, as group initiative goes; the fallen shrink to a thin line and
      are passed over; the party show their AC and passive Perception;
      **Stat block** on a monster opens its block in the reference;
    - each monster's hit points, with **Hit** and **Heal**, and ticked
      monsters (one at a time, or a whole block) taking one amount at once:
      **Hit**, **Half** (rounded down, for those who saved) or **Heal**;
    - a log of what changed, with **Undo**;
    - conditions as chips, each opening its rule as the SRD words it;
    - legendary actions, which come back at the start of the creature's
      turn, and legendary resistance;
    - the lair's turn on initiative 20 when a creature has lair actions.

    Stepping through turns never opens or folds a stat block: the
    reference only marks whose turn it is, and stays as the DM left it.
    The turn order is saved on the server as it goes, so a reload or another
    device carries on, until **End the fight**. Encounters are private to
    whoever they were made for, like conversations.
  - **Sessions**: the campaign's timeline, newest first: each session
    (recaps of past play numbered among them) with the start of its recap,
    a tap from its page: the recap, what happened (the journal, linked to
    the people, places and things involved), what it changed in the world,
    and the uploads it was read from, with older and newer sessions a tap
    away. Then **Add to a session**: paste or upload anything about
    what happened in one (a transcript, your notes, a player's recap, a
    recording) and say which session: a new one, with the date it was
    played, or one already recorded, which it **adds to**. The assistant
    reads it for what it is; adding to a session, it reads what the session
    has first, records only what's new or corrects what's wrong, and rewrites
    the recap to cover the whole evening. A live log shows what it's
    reading. **Nothing in the campaign changes until the DM says so:** the
    ingest comes back as the changes it would make (each fact with whose it
    is and what it sets, each journal line, each item) and a draft recap, to
    untick, reword and **Apply**, or **Discard**. A session's page lists the
    uploads it was **read from**, each with its own **Revert**: that takes
    back what the upload recorded, and its text, and leaves the session's
    other uploads alone (the recap goes back to what it was, if it was the
    latest). Background, lore and plans aren't something that happened in a
    session: they go under World, as books and notes.
    **From Pixel Recorder** (or any app that shares text): install Campaign on
    the phone (Chrome ⋮ → Add to Home screen → Install), then in Recorder
    touch and hold a recording → Share → Transcript (.txt) → Campaign. It
    opens on the shared transcript: pick the campaign and the session (the
    next one, or one it adds to), trim it if you like, and add it like
    anything else about a session.
    The app's manifest declares a share target (`/share`) and a service
    worker (`static/sw.js`) holds what's shared on the phone until it's sent,
    so a sign-in on the way loses nothing. Turn on Recorder's speaker labels
    and name the speakers: the ingest reads them.
    An ingest is a [job](#background-jobs): it continues with the page
    closed and survives restarts and deploys.
  - **World**: every person, place, item and quest, from the book and
    from play, with their current status and location. Filter it to what
    the table has touched. Above them, folded away, **Books and notes**:
    the books and notes, then **Add a book or notes** to upload module
    PDFs and notes. Each is **read** once (the digest, below), with what
    reading it costs asked first. Mark them DM-only (or switch one to
    Everyone later: players then see its text and what the world took
    from it), and search the text directly. Each entry in the world opens
    to a page with:
    - what's true now, what's no longer true, and rumors, each with its
      session range and source;
    - an "as of session N" slider;
    - its events;
    - a synthesized summary;
    - forms to add or end facts by hand, and to merge duplicates.

Locally there's no sign-in, the server listens only on this machine, and
you own everything. To put it on the internet, turn on Google sign-in
(`CAMPAIGN_AUTH=google`). The server refuses to listen anywhere but
localhost without it, unless you pass `--no-auth`. With sign-in on:

- **Campaigns are shared by invite link.** Each member is a DM (sees
  everything) or a player (sees only what the party knows), with owner,
  editor or viewer access. A campaign's **Members** page (the link by its name) manages this:
  owners change anyone's role and access, their own included (making
  someone else the DM, or playing in a campaign they set up), but a
  campaign always keeps at least one owner.
- **Character sheets belong to their players.** Everyone in the campaign
  can read them; their owner and the campaign's DMs can change them.
- **A character lives in one campaign**, on its **Party** tab. The sheet is
  the same character as the player-character entry in that campaign's
  world: the sheet shows its timeline, the world entry links to the sheet,
  and the assistant finds the sheet by any name the world knows it by.
  Renaming the sheet renames the entry and keeps the old name as an alias.
  Taking a character to another campaign (a sequel, a one-shot) copies it
  with **Copy to campaign…**: the copy changes on its own and links back
  to the original. On the Party tab, **+ Create a character** starts a
  blank sheet (named as it's made), and **Import a character** reads one in:
  from D&D Beyond, a scan or PDF of a paper sheet, a character file exported
  from the app, or another of your campaigns; or adds one whose sheet is kept
  elsewhere.
- **Who plays each character** is the campaign owners' to say (with
  sign-in on): on a character's page, **Change** gives them to a member, or
  to nobody (the table's), or makes an invite link for them: whoever takes
  it joins as a player and plays them. Whoever makes a character plays it
  until then.
- **Sheet numbers are worked out from their parts**, so they follow the
  character: raise Strength and every Strength attack, check and save
  goes up; level up and everything proficient does. An attack is its
  ability, proficiency, magic bonus and damage dice; AC is a formula
  (base plus ability modifiers, with a Dexterity cap for medium armor);
  max HP is the hit-dice total plus Constitution per level. Anything
  else is a bonus with a source: on what the item that grants it is (it
  counts while equipped, and attuned if it needs to be), or on the sheet for
  features and effects, which can be switched off (Rage, between fights).
  Click any number to see what it adds up from. **Statuses** are what's
  switched on in play: Rage, Concentration (on a named spell), Bless. A
  bonus can count only during one (Rage's damage), starting one can spend
  a resource (a use of Rage), and a rest ends them. Damage that only
  applies sometimes (Sneak Attack, "vs giants", a centaur's Charge) is
  **situational**: it's left out of the attack's damage and offered as a
  button on the roll, to add when it applies; adding one can spend a
  resource (a smite's slot). A status can say how many rounds it lasts
  (Rage: 10), which combat mode shows. **Attack options** are choices made before
  an attack roll: advantage or disadvantage, a change to hit and damage,
  and a reminder (Reckless Attack: "attacks against you have advantage").
  Each applies to the attacks it names, by ability, melee or ranged,
  weapon or spell, and weapon property (Great Weapon Master: heavy,
  melee). The editor has presets for the common ones. Dice can grow with a class
  (`(half_level:rogue)d6`), and items can raise an ability score or set
  it (Gauntlets of Ogre Power). Nicknames become the world entry's
  aliases. Sheets saved before this
  keep their numbers as flat amounts until edited.
- **Sheets can be kept elsewhere.** A party member who uses paper or
  another site is added with **Keep their sheet elsewhere**, under Import (and
  a link, if it's online). Their page shows where the sheet is and what they
  carry; the inventory, claiming, the world and recaps treat them like anyone
  else. **Import their sheet** there reads it in later, the same ways as a
  new one (or starts a blank one): what the party's inventory has for them
  stays, and only if it has nothing does what the sheet says they carry come in. A character
  nobody here plays is the table's: anyone in the campaign can look after
  what they carry. Encounters count them toward the party's size.
- **Sheets on D&D Beyond can be mirrored.** Importing from D&D Beyond (a new
  character, or one whose sheet was kept elsewhere) fetches it if
  it's public there; if not, someone who can see it opens its data link in
  their signed-in browser and pastes it. The app then shows D&D Beyond's
  numbers (its equipped items count, as they do there) and **Read it again**
  refreshes them; edits here are replaced on refresh, and **Keep it here
  instead** makes the sheet the app's own. What they carry stays the party
  inventory's: the sheet lists what D&D Beyond has that the inventory
  doesn't, and its coin, to bring in. Nothing signs in to D&D Beyond, polls
  it or writes back (`dndbeyond.py`; chat: `refresh_from_dndbeyond`).
- **The party's inventory** is one list of everything the party owns, by
  who has it: the party itself (loot nobody has claimed yet, and the
  shared purse), each character, and anyone they've left something with
  (the trident with Vulkan, to be reforged). It's on the Party tab, with a
  search and what it's all worth; each character's sheet and the Play
  view's Gear tab show what they carry with the party's unclaimed loot
  below it. **Claim**, **Give…** and **Put back** hand a thing to someone;
  **Sell…** takes it out of the party's things and puts the price in the
  seller's purse (or the party's), as one change that names the buyer.
  Coin can be added, spent, handed over, or **shared** evenly among the
  characters. Anyone in the campaign can change the party's own things
  and add to them; a character's things need the right to change that
  character. Every change is logged with who made it and the session, and
  shows on the item's and the character's world timeline.

  An item that does something points at **what it is** in the world: a
  world item whose definition says what it adds while equipped, whether it
  needs attunement and what one is worth. It's kept once, so every copy
  reads it: fix the Cloak of Protection and every cloak follows, and the
  sheets of whoever has one equipped count it. ✦ marks those items;
  **Bonuses & attunement…** edits the definition (editor access, as for
  the rest of the world). It's a world fact, so the DM can mark it **secret**: the party
  sees "Xiphos sword of magical" and nothing of what it does, and their
  sheets don't count it, until the DM marks it known. Mundane loot is just a
  name, how many, notes and what each is worth. Session ingests and chat
  use the same list (`inventory`, `add_items`, `give_item`, `sell_item`, `change_coin`,
  `define_item`). A character exported as JSON carries their things with
  them, and importing one (or scanning a paper sheet) puts them back.

  **Tapping an item says what it is and does.** First comes what the world
  knows about its world item (the book's lore, what's happened to it),
  then the **rules** for it as the SRD 5.1 words them. Those rules come
  with the app (`rules.py`, built from the SRD's markdown by
  `scripts/srd_rules.py`), so they work without loading a book. They
  cover magic items, spells, weapons, armor and adventuring gear, found by
  the name the table uses: "Potion of Healing", "Scroll of Sending" (the
  spell, at the scroll's save DC and attack bonus, with how spell scrolls
  work folded under it), "+1 Arrows" (+1 ammunition, then arrows), "Potion
  of Thunder Resistance", "Very nice dagger" (a dagger: 1d4 piercing,
  finesse, light, thrown). Long text is cut short behind **Read it all**.
  The assistant has the same lookup as the `rules` tool, and the book
  wins where it says otherwise.
- **Spells come from the campaign's spell catalog.** Every campaign has
  the SRD's 319 spells (with the names the Player's Handbook gives some:
  Tasha's Hideous Laughter is Hideous Laughter), and its own: spells from
  other books and homebrew, added once for every sheet, or its own wording
  of an SRD spell, which then stands for the SRD's there (`spells.py`, the
  `spells` table). A sheet names its spells and keeps only what's the
  character's about each: prepared, where it's from (a feat, an item),
  what it spends, notes. So a spell reads the same on every sheet.

  **Choose spells…** on a sheet, one per casting class, picks spells off
  the class's list up to the highest level it can learn, saying how many
  cantrips and spells it knows or prepares (by the SRD's class tables;
  the Eldritch Knight and Arcane Trickster too): tick to add, untick to
  take off, ▾ for what a spell does. A wizard's new spells go in their
  spellbook, to prepare. **Any spell** is for one from elsewhere (a feat,
  an item). **Not listed? Add a spell…** says what a spell the catalog
  hasn't got is, for the whole campaign; anyone in the campaign can add
  one, and editors (or whoever added it) can change it, rename it (the
  sheets with it follow) or take it out again. A sheet read from D&D
  Beyond, a scan or a JSON file brings the spells the campaign hasn't got
  into its catalog, with what the source says of them; a character copied
  to another campaign brings theirs. The assistant has the same catalog
  (`spells`, `define_spell`). The SRD's spells are built into
  `srd_rules.json` from [5e-database](https://github.com/5e-bits/5e-database),
  which has the ones the SRD markdown is missing.
- **Paper sheets can be scanned in.** Importing **From a paper sheet** takes
  a photo or PDF of a filled-in sheet; Claude reads it into a new character
  (or the sheet of one kept elsewhere) (`CAMPAIGN_SHEET_MODEL`, default `CAMPAIGN_MODEL`) and lists
  anything it couldn't make out in the sheet's notes, so you can correct
  those by hand. It records numbers as parts, and lists anywhere the
  parts don't add up to what the sheet prints. While reading, it can search the campaign's reference
  material (as the uploader sees it, so a player's scan doesn't see
  DM-only books): it looks up abbreviated or unfamiliar classes,
  subclasses, species, features and spells, such as a setting's own
  subclasses, and fills in what named magic items do. Reading takes a minute or two and is a
  [job](#background-jobs), with its progress shown on the Party tab.
- **An admin page** manages users and app-wide invites.
[docs/deploy.md](docs/deploy.md) covers running it on the homelab cluster:
the container image, Kubernetes manifests, the Caddy route, and the
CI/release workflows.

## Command line

```bash
# create a campaign: --role dm or --role player
uv run campaign new "Curse of Strahd" --role dm

# load reference material (PDF, Markdown or text)
uv run campaign add-source ~/books/curse-of-strahd.pdf --title "Curse of Strahd"
uv run campaign add-source notes/homebrew.md --kind notes

# ask questions
uv run campaign ask "What's the stat block for the Death House grick, and what treasure is in its lair?"
uv run campaign chat          # conversation; tell it what happened and it records it

# after a session
uv run campaign ingest session-07.txt --date 2026-10-25   # or a .m4a/.mp3 with the audio extra
uv run campaign ingest my-notes.md --number 7             # more about session 7: adds to it
uv run campaign journal
uv run campaign state --kind quest --status active
uv run campaign sessions      # each session and the uploads it was read from
uv run campaign revert 12     # take back upload 12 (what it wrote, and its text)

# character sheets (each belongs to a campaign: -c picks it)
uv run campaign char import examples/character.json -c curse-of-strahd
uv run campaign char show "Brannoc Ashvale"
uv run campaign char hp "Brannoc Ashvale" -- -9
uv run campaign char rest "Brannoc Ashvale" --long
uv run campaign char set "Brannoc Ashvale" '{"conditions": ["poisoned"]}' --reason "the ghoul's claws"

# people (only with sign-in on; see docs/deploy.md)
uv run campaign users add you@example.com --admin --claim-unowned   # the first admin
uv run campaign invite -c curse-of-strahd --role player             # prints an invite link
```

With more than one campaign, pass `-c <slug>` or set `CAMPAIGN=<slug>`.

### Digesting reference material

```bash
uv run campaign add-source curse-of-strahd.pdf --digest   # or the checkbox in the web UI
uv run campaign digest            # digest (or resume) everything not yet digested
uv run campaign outline 1         # print the outline with section summaries
```

The digest turns a module into these things the assistant can use:
- **An outline**: a summary for the book, each chapter, and each section,
  with page ranges. The book and chapter summaries are part of every chat's
  system prompt. The `outline` tool drills into deeper sections.
- **A catalog** of NPCs, monsters, locations, items, quests, factions and
  lore. Each entry has aliases ("the hag", "the burgomaster"), pages, and key
  facts with exact numbers. Keyed
  areas carry their map key ("C3", which works as a name), read-aloud text,
  and traps and checks with their DCs; anything of value is listed as
  treasure where it lies. The catalog becomes the world model's starting
  state (session 0; see [The world model](#the-world-model)).
- **The tables** to roll on: random encounters, treasure, rumors, each row
  as printed.
- **Every stat block**, word for word, in its printed parts: the type line,
  AC, HP, speed and ability scores; saves, skills, vulnerabilities,
  resistances, immunities, senses and languages each as a line of its own;
  then traits, actions, bonus actions, reactions, legendary actions (with
  the paragraph that says how many a round) and lair actions. Each joins
  the creature the book's text names (Sydon's block joins "Sydon, Lord of
  Storms"), or is a monster of its own.
- **Which stat block a creature uses**, where the book runs it on another's:
  "Aetala (NG veteran)", "two hunters (LG scouts)", a boar that is the
  bestiary's great boar. The encounter card and the `stat_block` tool follow
  that to the stat block, in any loaded book (the SRD's veteran, the
  appendix's Great Boar), and show it under both names ("Corrupted White
  Boar", run as the Great Boar); what the adventure changes stays with the
  creature. A name a fight gives finds, of everything called that, the
  creature with a stat block: "Sydon" is a piece of lore about the Titans
  and the Titan himself, and a fight wants the Titan.

Facts are what the book says is true: what a character claims is kept as
theirs ("Anni says…"), and where something is keeps the book's whole
placement (the chest *under the tables*, *beneath the violet fungus*).

Stat blocks are read apart from the rest. Code finds every one by its
Armor Class line, wherever the book's outline put it: a PDF often splits a
block across sections (Sydon's legendary actions sit under an outline entry
of their own) and interleaves its columns with the text around it.
- **The text around each block** goes to a call of its own: from its title
  to the next block's, or further either way where nothing marks where
  blocks start, and from a PDF, from further back, since a block's name and
  parts can come before its Armor Class line. The call also gets the
  heading paths of the sections that text spans, which name the creature
  when its own heading doesn't ("Attributes").
- **Blocks printed together are read together.** Two Armor Class lines with
  no challenge line between them, and no title over the second, are a page
  printing blocks side by side, their lines alternating (the great boar
  and the white stag on p. 396). One call gets both, each Armor Class line
  marked with its number, and tells their entries apart.
- **Only rules.** Lore beside a block, even under a bold heading like a
  trait's ("Constructed Nature. Bronze automatons are the ultimate
  soldiers…"), is left out.
- **Read with Sonnet at least** (`CAMPAIGN_STATBLOCK_MODEL`), whatever
  cheaper model the source's summaries use: stat blocks are the part that
  has to be exact, and there are few of them.
- **The labelled lines** a single block's reading leaves out are put back
  from the text.

For a fight, the `encounter` tool takes the creatures and how many of
each (with the adventure's changes to any of them, like "45 HP, vulnerable
to fire") and gives back their stat blocks, their XP and the encounter's
difficulty for the party by the DMG's rules. The party is the campaign's
own, as it is whenever the fight is looked at (how many characters, and the
average level of those whose sheets are here), unless one was asked for ("a
one-shot for four 3rd-level characters"); the tracker can change it. The
card says what it was worked out from: how far past the deadly threshold,
the XP as the DMG counts it, and whose party. It's saved as one of your encounters, under a
title the assistant gives it, and the answer shows it as an encounter card:
the difficulty, every stat block, and a button to run it (see
**Encounters** above). Each creature can show the book text
its stat block was read from, to check it against. In any stat block, an
attack has a button that rolls to hit and all its damage at once (dice
doubled on a natural 20), a recharge ability rolls its d6, and "3/Day"
abilities, legendary actions (as many as the creature takes a round) and
spell slots get tick boxes. A spellcasting entry's lists are shown a line
each.

For running a session, the chat and MCP tools `stat_block`, `treasure`
(what's at a place, and what the party has already taken) and `roll_table`
work from these. `rules` gives the SRD's own words for a magic item, spell,
weapon, armor or piece of gear.

See [How the digest works](#how-the-digest-works) for the caching rules.

### Background jobs

Anything slow that turns an upload into campaign data is a **job**: a
session ingest, or reading a character sheet from a scan. Asking for one
stores the upload and adds a row to `jobs` saying what's wanted; a loop in
the server (`jobs.JobLoop`) works through them oldest first. The row is
the whole truth, so it doesn't matter whether the page stays open, and a
job interrupted by a restart or a deploy is simply run again from its
input: each kind is safe to redo (an ingest changes nothing until the DM
applies it; a scan recognises the character its own earlier try made), and
keeps what it has already paid for (a transcription, the read sheet) in
its input so a redo doesn't buy it twice. Progress is written to
`job_log`, which the page shows live. Failures retry after 1 and 4
minutes, then show **Retry**; a failure that retrying can't fix (a file
that isn't a sheet, a character name already taken) fails at once.
**Cancel** stops a job at its next step and undoes what it wrote;
**Dismiss** puts a failed one away (it's cancelled, and leaves the list),
say when a later upload did what it couldn't. A new
kind is a function in `jobs.KINDS` plus an endpoint that adds the row.

**Digesting is a target, not a job.** The page calls it reading.
Clicking **Read the book** records on the
source which model it should be digested with; a loop in the server
(`digest.Reconciler`) compares that with the digest cache and runs
whatever's missing. It keeps no state of its own, so it doesn't matter
whether the page is open, the server restarts or a deploy replaces it: the
next pass picks up from the database, and nothing finished is paid for
twice. **Stop** clears the target (calls already in flight finish and are
kept). A section that fails is retried after 1 and then 4 minutes, then
waits until someone clicks **Retry the failed parts**, so a broken section can't run
up a bill.

**In the web UI**, uploading doesn't digest unless you tick the box. The
source's line shows a rough dollar estimate (the calls, tokens and model on
hover), and **Read the book** asks before spending it. The first estimate is a guess; once
a few sections have been digested with the same model, it uses their
measured token counts. While a digest runs, the source's page refreshes on
its own: sections fill in as they finish, each one's entities can be opened
before the whole book is done, and the status line shows what's been spent.

### Using it from the Claude app (remote MCP)

When the web app runs with sign-in on, it also serves the tools over MCP at
`<public url>/mcp`, for every campaign you belong to. In claude.ai (desktop
or mobile), add it under Settings → Connectors as a custom connector; the
**Account** page (click your email) shows the URL. Claude sends you to the
app to sign in with Google and asks you to allow it, then acts as you:

- **Your view of each campaign.** Every tool takes the campaign's slug
  (`list_campaigns`); in a campaign where you're a player it gets the
  spoiler-filtered world, and changing the world needs editor access.
  Anyone in a campaign can add their own character (`create_character`),
  which is how a photographed or scanned paper sheet gets entered.
- **The app's own assistant** (`ask_assistant`): asks the Ask tab's chat a
  question, as you, and returns its answer, the lookups it made and what
  it cost. The exchange is saved as one of your conversations, so it can
  be read and continued in the app. Useful for testing how the app answers.
- **Digests, for development** (`digest_status`, `digest_source`; editor
  access): each source's digest progress, the models it was digested with
  and what it cost; and digesting a source again, with a model of its own
  if you like (a cheap one for a bestiary, a stronger one for an
  adventure; otherwise the source keeps its model, or gets
  `CAMPAIGN_DIGEST_MODEL`). The app's own Digest button only finishes a
  digest; anything more involved stays a tool, to keep the UI simple.
- **Taking a write back** (`retract_fact`, `delete_journal_entry`): a fact
  or journal entry recorded in chat or by hand by mistake is deleted as if
  it had never been written (a value it replaced is current again). The
  chat assistant uses them when told something it recorded was wrong.
  `end_fact` is for what was true and stopped being true.
- **OAuth 2.1** (`oauth.py`): dynamic client registration, PKCE, codes and
  tokens stored as hashes, access tokens for an hour and rotating refresh
  tokens for 30 days, all tied to your user. The Account page lists
  connected apps and disconnects them; removing a user revokes theirs.

### Using it locally from Claude Code or Claude Desktop (MCP over stdio)

The same tools are also available over local MCP, against the database on
this machine. Claude Code or Claude Desktop can then be the assistant, and
no API key is needed:

```bash
claude mcp add strahd -- uv --directory /path/to/campaign run campaign mcp -c curse-of-strahd
```

Add `--read-only` to expose only the lookup tools.

## How it works

```
 PDF / notes ──chunk by heading──▶ chunks + FTS5 index ◀── search_reference / read_reference
 digest ─────apply as session 0──▶ world model: entities, aliases, facts over sessions, events
 transcript ──Claude + tools────▶ the same world model, dated to that session; session recap
 chat ────────Claude + tools────▶ same tools; reads and writes
 character sheet (JSON, validated) ◀── update_character / `campaign char …`; linked to its pc entity
```

- **Storage** (`db.py`): one SQLite file. Reference text is split into
  chunks at headings, so a stat block or a room stays together. The chunks
  are indexed with FTS5 (BM25). Campaign state is the world model
  (`world.py`, below).
- **Retrieval** is agentic and doesn't use embeddings. Claude searches, then
  reads the full chunk or page before quoting numbers. Proper nouns and game
  terms dominate D&D questions, and keyword search handles those well.
  Embeddings can be added later if fuzzy questions turn out to miss.
- **Ingest** (`agent.py`): an upload is material about one session: a
  transcript, notes, a recap. Claude reads the current state (and, for a
  session already recorded, what it has), matches mangled speech-to-text
  names to known entities, records what changed, and writes the session's
  recap. Applied, the upload is an ingest run with its text as a searchable
  source; a session is built from as many as it was given, and reverting one
  deletes its run. Sheets are updated only when the material states a change
  outright.
- **Spoiler safety** is enforced in the database layer, not just in the
  prompt. In player campaigns, `dm_only` sources are hidden, and so is every
  fact the party hadn't learned by the session in question.
- **Model**: Claude Opus 5.5 with adaptive thinking (`CAMPAIGN_MODEL` to
  override), with server-side refusal fallback enabled. Prompt caching keeps
  the repeated transcript cheap across the ingest tool loop.

## The world model

All sources feed one model of the world (`world.py`):

- **Entities** are identity only: a kind, a canonical name and aliases. The
  book, transcripts and chat all attach to the same entity, so "Morgantha",
  "the windmill hag" and "the baker" are one record.
- **Facts** are true over a range of sessions, according to a source.
  Session numbers are the clock, and session 0 is the world before play,
  which is what the book describes.
  - A fact with an **attribute** (status, location, holder, disposition,
    leader, allegiance, condition…) fills a single-valued slot. Recording a
    new value ends the old one at that session.
  - A fact without one is a statement that holds until it's ended.
  - Nothing is overwritten, so the assistant, the UI and the CLI
    (`campaign entity NAME --as-of 4`) can show the world as it was at any
    session, and where play diverged from the book.
  - Facts can also be **rumors** or **possibilities** rather than
    established facts.
- **Knowledge is per fact.** Each fact records since when the party has
  known it, so a player campaign can know Morgantha runs a bakery long
  before learning she's a hag.
- **Events** are the journal: what happened in which session, linked to the
  entities involved.
- **Runs** record who wrote what: a digest being applied, a session ingest,
  a chat, a manual edit. Undo works per run. Reverting a session removes
  exactly what its ingest recorded and reopens the facts it ended.
  Re-ingesting a session replaces the previous ingest of it.
- **Re-applying the book is safe.** It happens when a digest changes and is
  skipped when nothing did. Entities are matched by name and alias, so facts
  from play stay attached, and a book fact the table ended or learned keeps
  that history.
- **Summaries are synthesized** from all of an entity's facts and events,
  and cached under a hash of them, so they're rewritten only when something
  changed.

## How the digest works

The document's section tree comes from the PDF's outline (bookmarks),
Markdown headings, or 12-page groups when there's neither. Claude reduces
that tree bottom-up (`digest.py`):

- **Leaves** are sections' own text, split into parts above ~40k characters.
  Runs of small sibling sections are packed into one call. Claude returns a
  summary, the entities in that text, and its tables.
- **Branches** see only their children's digests, never raw text. Claude
  returns a summary of the section and says which children's entities are
  the same thing under different names. The merge itself is done in code,
  which refuses groups that mix kinds of thing (a named creature may be an
  npc or a monster) or are too big to be one thing. Exact duplicates are
  merged without asking.
- **Applying the catalog** to the world matches entries to entities by their
  own names, and by naming aliases only: a title ("the Titan"), a
  description ("the old boar") or a map key ("C3") can belong to several
  things, so it never joins two entries into one. A new version of these
  rules (`world.APPLY_VERSION`), or of the digest, takes effect when a
  server starts: it plans every source again (with a digest target or not,
  so one without shows what's left), digests what changed for those with
  one, and applies cached catalogs again.
- **Stat blocks** are read beside the tree, not in it: one call per block,
  on the text around it (see [Digesting reference material](#digesting-reference-material)).
- **The root's** entities, then the stat blocks read so far, become the
  source's catalog. Tables are passed up unchanged. A stat block that
  fails doesn't hold the book up: the catalog is applied without it, and
  again once it's read.

Each node's output is cached under a hash of exactly what produced it:

```
leaf key       = H("leaf",      LEAF_VERSION,      model, title, text)
branch key     = H("branch",    BRANCH_VERSION,    model, title, H(output of child 1), H(output of child 2), …)
stat block key = H("statblock", STATBLOCK_VERSION, model, text around it)
```

So:

- **Editing one section** re-digests that leaf and the branches above it.
  Nothing else is redone.
- **A text change that doesn't change a leaf's digest** stops there. Parents
  hash their children's *outputs*, not their text.
- **Re-uploading, re-chunking**, or loading the same book into another
  campaign costs nothing.
- **Interrupted or failed runs resume** where they stopped. A failed section
  doesn't block its siblings.
- **It runs wide.** Every source waiting for a digest runs at once, with
  up to `CAMPAIGN_DIGEST_CONCURRENCY` calls in flight between them
  (default 32), and a section starts as soon as its own subsections are
  done, so a slow one holds up only the sections above it. The calls are
  just waiting on the API, so the limit is the account's rate limits, not
  the server: when the API says to slow down (429), the client waits as
  long as it asks and tries again, up to 10 times, before a section counts
  as failed.
- **Bumping `BRANCH_VERSION`** after changing the reduce prompt redoes only
  the branches. **Bumping `LEAF_VERSION`** redoes everything. Changing the
  model (`CAMPAIGN_DIGEST_MODEL`) also gives new keys.

The cache isn't tied to a source, so deleting and re-uploading a book is
also free.

## Status and next steps

Working and tested (`uv run pytest`): storage, PDF/Markdown chunking and
section trees, search, the world model (supersession, as-of queries,
per-fact spoilers, run-based revert, merges, book re-application), character
sheets, CLI, MCP tool registration, the web API including background ingest
and digest jobs, the clean-start path for old databases, and the agent loop
and digest cache rules against a scripted fake API. The web UI was also exercised in
headless Chromium at desktop and phone widths.

Not yet exercised: live API calls end to end against a real module (the
digest's request shape is checked against the real SDK, but it hasn't run
against the API), and
audio transcription (`transcribe.py` uses faster-whisper but hasn't been run
here). Likely next steps:

- **Speaker diarization** for recordings, so the transcript says who spoke.
- **Ask from the web UI**: a chat box on the campaign page, using the same
  agent as `campaign chat`.
- **In-game dates** as a finer clock than session numbers.
- **Scanned PDFs** need OCR. Text-layer PDFs work as they are.
- **Batch API for digests**: leaves don't need to finish quickly, and the
  Message Batches API costs half as much.
- **Embedding search** as a second retriever, if lookup and keyword search
  still miss things.
