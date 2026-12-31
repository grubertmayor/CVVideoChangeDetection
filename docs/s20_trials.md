# S20: trials of the comparator network

The number: share of the noise tracks that fall away while 99 % of the tracks with an object stay, mean of day and night, out of
fold (every video judged by a network that did not learn from it). «Learned» is the same number on the videos the network
learned from: a large gap means it learned the videos by heart. Every trial is one line, the failed ones too.

Commands: `python -m tools.comparator.train <name> --set ...` (the settings are in the column «what»; all others as in `DEFAULTS`).
