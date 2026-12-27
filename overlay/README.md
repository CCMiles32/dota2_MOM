# Midway of Madness shop suggestion overlay

A small always-on-top window with one button, **Shop suggestion** (or press **F8**).
It takes a screenshot, reads the shop from the picture, and splits 100 "buy points"
between the items on offer for your hero. The best buy gets a green box drawn around it
in the shop, and each worthwhile item gets its points shown beside it.

It only looks at the screen. It does not read the game's memory or files, and it does
not send any input to the game.

## Use

1. Set Dota 2 to **Borderless Window** (Settings > Video). An overlay cannot draw over exclusive fullscreen.
2. Double-click `Shop Overlay.bat`. The first run installs the Python packages and downloads the data.
3. Pick your hero and difficulty in the overlay. Drag it by its title to move it.
4. Open the shop in a run and press the button or F8.

Run `python setup_data.py` again whenever you want fresher win-rate data.

## How it works

- **Reading the shop** (`shop.py`): Windows' built-in text recognition reads item names, prices, your gold
  and the stage (`ocr.py`). Item icons are matched against the 187 item pictures (`icons.py`). The two
  cross-check each other, so an item is found even when one of them fails.
- **Scoring** (`shop.py`, `mom_data.py`): each item's value is its win-probability added (WPA) for your
  hero at this stage, from the project's published dashboard data, minus what its gold is worth if kept.
  The same lookup order and gold constant as the dashboard's shop simulator are used. The 100 points are
  split in proportion to that value. Items you cannot afford, or that are worth less than keeping the
  gold, get 0. If nothing is worth buying it says to save your gold.

## Limits

- Augments, the lives offer and rerolls are not scored, only items.
- The augment attached to an item (for example an Eldritch penalty) is not taken into account.
- The three build targets at the top are read but get no points: you buy their parts, not the target.

## Test without the game

    python shop.py test/shop_example.png npc_dota_hero_shredder
    python app.py test/shop_example.png --demo
