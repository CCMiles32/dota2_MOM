# Midway of Madness shop suggestion overlay

A small always-on-top window with one button, **Shop suggestion**. It takes a screenshot,
reads the shop from the picture, and splits 100 "buy points" between everything on offer
for your hero. The best buy gets a green box drawn around it in the shop, and each
worthwhile offer gets its points shown beside it.

It only looks at the screen. It does not read the game's memory or files, and it does
not send any input to the game.

## Windows

1. Set Dota 2 to **Borderless Window** (Settings > Video). An overlay cannot draw over exclusive fullscreen.
2. Double-click `Shop Overlay.bat`. The first run installs the Python packages and downloads the data.
3. Pick your hero and difficulty in the overlay. Drag it by its title to move it.
4. Press **Read my items & augments** (**F9**) whenever what you hold changes. It notes the hero, items and
   souvenirs on the HUD, and the augments listed in an open item augment panel. It is kept until you press
   it again or "New run".
   Souvenirs are not read from their pictures. Hover each one so its tooltip shows and press
   **Read hovered souvenir** (**F10**): the name is read from the tooltip text on the right half of the
   screen and added to your list. F10 changes nothing but the souvenir list, and they are kept until "New run".
   Click a "seen ✕" entry under "My items & souvenirs" to drop a wrong one.
   Press **–** on the overlay or **F7** to shrink it to its title during a fight, and again to bring it back.
5. Open the shop in a run and press **Shop suggestion** (**F8**). It reads only the shop and scores it
   against what was last noted.

## Linux

1. Install Tesseract and Tk, for example:
   - Debian/Ubuntu: `sudo apt install tesseract-ocr python3-tk python3-venv`
   - Arch: `sudo pacman -S tesseract tesseract-data-eng tk`
   - Fedora: `sudo dnf install tesseract python3-tkinter`
2. On Wayland, also have one screenshot tool installed: `grim` (Sway, Hyprland), `spectacle` (KDE) or
   `gnome-screenshot` (GNOME). To use another, put `"screenshot_cmd": "yourtool --flags {file}"` in `settings.json`.
3. Run `./shop-overlay.sh`. The first run makes a virtual environment and downloads the data.
4. Set Dota 2 to Borderless Window, open the shop and press the button.

To press the button from a key, bind this command to a key in your desktop's keyboard settings:

    /path/to/overlay/.venv/bin/python /path/to/overlay/app.py --trigger
    /path/to/overlay/.venv/bin/python /path/to/overlay/app.py --trigger-items   (Read my items & augments)
    /path/to/overlay/.venv/bin/python /path/to/overlay/app.py --trigger-souvenir   (Read hovered souvenir)
    /path/to/overlay/.venv/bin/python /path/to/overlay/app.py --trigger-minimize   (shrink / restore)

Linux notes: the numbers drawn over the shop cannot let clicks through, so clicking one removes them
(they also clear by themselves after 20 seconds). On Wayland the overlay runs through XWayland, the same
as Dota does by default, which is what lets it stay on top. With fractional display scaling the marks can
land off target; the list in the overlay is still right.

## What you see

The window reads top to bottom like an in-game guide:

- **The top pick** is a card with the item's picture, its price, the main reason, and small tags for the
  numbers (win chance, damage, "in your plan"). A red card says to keep your gold.
- **With a plan, two cards**: once you build around something or pick items, the answer splits into "For
  your build" (the offer that moves your plan forward) and "Best win chance here" (what the model alone
  rates highest), or one card when they are the same offer. An item you picked by hand, and each of its
  parts, counts 2.5 times as much and never less than 1 win-chance point, so your picks lead unless
  something else is far better.
- **Augments in this shop**: every augment on offer is listed, alone or attached to an item, with its rarity
  and price. The ones for an ability or souvenir you build around, or for a souvenir you hold, are starred
  and listed first.
- **Also good**: the next four offers, each with its picture, price, one line of why, and its points out of
  100. "Show all" lists every offer on one line each. Rest the pointer on a picture for the full reasons.
  Items that come with an augment say which one and its rarity; items carrying an Eldritch penalty say so.
  Things you already own are listed separately and get no points.
- **Every section folds.** Click a heading (Suggestion, Also good, Augments in this shop, Your build, You
  hold) to fold it to one line or open it again; the overlay remembers which are folded. Folded, the
  suggestion shows just the item names.
- **Your build**: the abilities and souvenirs you build around, and each item you starred with its parts:
  which you hold (tick) and which are on sale in the shop just read (gold bar).
- **Pick items**: the button beside YOUR BUILD lists every item you could aim for with the win chance it
  adds for you (given your hero, what you hold and what you build around), best first and coloured by size.
  Type to find one; click to put it in your build or take it out. Your picks are listed under Your build with their parts, and shop suggestions favour them. Each number judges
  the item on its own, so they compare items but do not add up.
- **You hold**: pictures of your items, then your souvenirs and augments in words. "edit" lets you add or
  remove by hand; "new run" clears everything.
- **The gear** opens the rarely used settings: typing your gold, the labels over the shop, the read-out.
- **Gold**: read from the screen. If it reads wrong or is missing, type your gold in the Gold box under the gear; leave it
  blank to go back to reading it.
- **Your hero, gold, items and souvenirs are read off the HUD** each time you press the button: the hero
  name above the portrait, the gold counter, the item pictures in your inventory and the round souvenir
  pictures under SOUVENIRS. They show in "My items & souvenirs" marked "seen". Add anything it missed by
  typing the name and pressing Enter (stash and backpack items, for example); "New run" clears what you typed.
- **Augments on your items**: open an item's augment panel (the one with AUGMENT TOTALS on the right) and
  press **Read my items & augments**. The augments listed there are remembered, shown in "My items & souvenirs", used for the
  recorded pairings, and a shop augment you already have is marked as stacking.
- **Checking the read**: with "Show what was read, over the shop" ticked, each thing in the shop gets a
  small blue label under it with the name and price the overlay read (and the augment on it), so a
  misread is easy to spot. A tooltip left open over the shop hides what is under it.
- **Pinned build targets count more.** Pin a build card in the shop and its parts score higher.
- **The model**: when `model/state_model.txt.gz` and the `lightgbm` package are present, each offer is
  valued by a model of the whole situation (hero, difficulty, round, gold, every item, augment and
  souvenir you hold): your chance of winning the run after buying it, minus the chance after keeping the
  gold. The list shows it as "model +2.8", and the header shows your current win chance. The model was
  trained by `analysis/state_model.py` on 52,466 matches; on matches it never saw, its ratings of
  purchases of the same size matched real results at 0.92 of their rated size. It learns from what players
  did, so it cannot rate things nobody bought, and an offer it does not know falls back to the item record.
  Pick a difficulty in the overlay for the model to use ("All" is treated as difficulty 5).
- **Build around**: in the box beside YOUR BUILD, pick abilities and souvenirs for your hero. With nothing
  picked the path is the model's best build for the hero. With something picked, the model imagines
  you already holding it (the souvenir and its augments, the ability's augments) and the path becomes the
  items that raise your win chance most from there, with how much of each is due to your choice and how many
  recorded runs the choice rests on. Shop suggestions are then judged the same way: offers that are a target
  item, a part of one, or an augment for what you chose count 1.5 times as much. When a target item is on
  sale just out of reach and the gold that typically arrives before the next shop would cover it, a SAVE
  line says so and purchases that would put it out of reach are marked down. The weights are set by hand,
  and the save advice assumes the item is still there next shop, which is why it tells you to pin it.
- **Recorded pairings**: when context data is available, each offer is adjusted by how it did in matches
  where the player already held each thing you own (an item or a souvenir), for your hero when there are
  enough games and across all heroes otherwise. The list shows each adjustment and how many offers it
  rests on, for example "+0.6 with your Keen Beacon (312 offers)".
- **What you own changes the scores**: a part that combines with one of your items is valued by the item
  it makes, duplicates of what you have get 0, and a souvenir augment only scores if you own its souvenir.
- **Souvenir or augment screens**: press the button on Crumpy's free souvenir pick at the start, or on the
  reward after a boss (souvenirs versus a random souvenir augment), and the cards are ranked the same way,
  out of 100, with the cost printed on each card shown beside it.
- **Damage**: when the damage model files are present (`model/damage_*.gz`, trained by
  `analysis/damage_model.py`), each offer shows the change in your damage per second it is expected to
  bring. If you build around an ability, the number is that ability's damage instead, and it counts toward
  the offer: 0.05 win-chance points for each 1% (a weight set by hand), capped at 60%. Damage is not
  winning, so it never replaces the win-chance model.
- **Augment rarity**: the rarity printed under an augment (Common, Uncommon, Rare, Legendary) is read and
  turned into the level it is sold at (1 to 4), so a rarer augment is scored as the stronger thing it is.
- **Best souvenirs and augments on record**: at the bottom; opens a list of the items, antiques, augments and
  souvenirs with the highest win-rate gain for your hero at the chosen difficulty, starting with the augments
  for the souvenirs you own.

Run `python setup_data.py` again whenever you want fresher win-rate data.

## Optional: the game link

By default the overlay only looks at the screen. If you tick **Game link** under the gear, it also takes your
hero, gold and carried items from Dota itself through Game State Integration (GSI), a feature Valve built
into the game for companion tools. That removes misread gold and heroes and keeps your items up to date
without pressing the read button. The shop, souvenirs and augments are still read from the screen.

1. Tick "Game link" under the gear. The overlay writes one file,
   `gamestate_integration_mom_overlay.cfg`, into Dota's `game/dota/cfg/gamestate_integration` folder.
2. In Steam, add `-gamestateintegration` to Dota's launch options, then restart Dota.
3. A "● game" mark beside the title turns green while Dota is sending.

Unticking it removes the file again (`python gsi.py --remove` does the same; `--where` shows the path).
Dota sends only what you can already see as a player, and only to this machine (127.0.0.1). The overlay
never reads the game's memory and never sends anything to the game. GSI is Valve's own feature and no ban
for using it is known to us, but Valve publishes no rule that promises it is allowed, so it stays off
unless you turn it on. The last message received is kept in `captures/gsi_last.json` for checking what a
game mode sends.

## How it works

- **Reading the shop** (`shop.py`): text recognition reads names, prices, your gold and the stage (`ocr.py`:
  the engine built into Windows, or Tesseract on Linux). Item icons are matched against the 187 item pictures
  (`icons.py`). The two cross-check each other, so an item is found even when one of them fails.
- **Augments and souvenirs**: the augment panel, and the augment attached to an item, are matched to the
  data by their title and stat names. Souvenirs offered as limited time offers are matched by name.
- **Scoring** (`shop.py`, `mom_data.py`): each offer's value is its win-probability added (WPA) for your hero
  at this stage, from the project's published dashboard data, minus what its gold is worth if kept.
  A part is valued mainly by the item it builds into: it earns that item's WPA in proportion to how much
  of the remaining cost it covers (reduced when you cannot afford to finish the item this visit), plus
  half of the part's own record. If a part combines with something you own into a better item, that item
  is used instead. An item that comes with an augment gets the augment's value added. The same lookup order and gold constant as the
  dashboard's shop simulator are used. The 100 points are split in proportion to that value. Offers you
  cannot afford, or that are worth less than keeping the gold, get 0. If nothing is worth buying it says to
  save your gold.

## Reading the pick out loud, in your own voice

Tick "Read the top pick out loud" and the overlay says the top pick after each shop suggestion ("Buy,
Staff of Wizardry"). It plays short clips from `voice/`, one per phrase, so no speech model runs during
the game. Anything without a clip is spoken by the system voice.

    python voice_pack.py --list      # writes voice/phrases.tsv: every phrase and its file name
    python voice_pack.py --system    # Windows: fill missing clips with the system voice
    python voice_pack.py --check

To use your own voice, clone it on your own computer (needs an NVIDIA graphics card, or patience):

    python -m venv ../.venv-voice
    ../.venv-voice/Scripts/python -m pip install torch==2.6.0 torchaudio==2.6.0 --index-url https://download.pytorch.org/whl/cu124
    ../.venv-voice/Scripts/python -m pip install chatterbox-tts sounddevice soundfile
    ../.venv-voice/Scripts/python record_voice.py     # reads you a passage and records 40 seconds
    ../.venv-voice/Scripts/python clone_voice.py      # about a second per clip on an RTX 2080

The recording and the clips stay on your computer and are not committed. Only clone your own voice, or
one you have permission to copy. Redo single clips with `clone_voice.py --only "Power Treads"`.

## Limits

- The lives offer and rerolls are not scored.
- Eldritch penalties are shown but do not lower an item's score.
- The build targets at the top are read but get no points: you buy their parts, not the target.
- When a price cannot be read, the item's normal price is used.
- Augments on your items are only known after you open an item's augment panel and press the button
  (see below); the list is kept until "New run".
- "Given what you own" win rates come from `context_wpa.json`, which `analysis/shop_wpa.py` writes and the
  dashboard publishes. Until the published site includes it, `setup_data.py` reports "context data: not
  published yet" and item scores do not change with your souvenir; only its augments are valued.
- An item tooltip left open over the shop can be read as an extra offer.
- The souvenir screens (Crumpy's free souvenir at the start and reward after each boss) were tuned on
  frames from gameplay videos. Other event stalls are matched by name only and are untested.

## Test without the game

    python test/check_example.py
    python app.py test/shop_example2.png --demo
