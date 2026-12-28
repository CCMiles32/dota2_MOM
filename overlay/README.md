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

- **The list**: every offer with its points out of 100. Items that come with an augment say which one, and
  items carrying an Eldritch penalty say so. Things you already own are listed separately and get no points.
- **Gold**: read from the screen. If it reads wrong or is missing, type your gold in the Gold box; leave it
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
- **Build around**: open "Build around" and pick abilities and souvenirs for your hero. The model imagines
  you already holding them (the souvenir and its augments, the ability's augments) and lists the six items
  that raise your win chance most from there, with how much of each is due to your choice and how many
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
- **Best build**: starts with the augments for the souvenirs you own, then opens a list of the items, antiques, augments and souvenirs with the highest win-rate gain
  for your hero at the chosen difficulty, so you can see what to build toward.

Run `python setup_data.py` again whenever you want fresher win-rate data.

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
