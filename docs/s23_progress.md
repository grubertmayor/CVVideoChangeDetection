# S23 progress: one table, E+ against our program, on real videos that begin with an empty scene

Spec: `docs/s23-two-algorithms-table-prompt.md` (not in git). Code `tools/acontrario/real.py`, tests `tests/test_acontrario_real.py`, starts
`tools/acontrario/real_starts.json`. Nothing of the program, its presets or `params.py` is changed.

- **E+**: bare SuBSENSE + a contrario + CUSUM, `work.BEST` of S22 as it is. **G**: the whole pipeline of `master`, SuBSENSE, Simple.
- Both begin at the first picture of an empty stretch of at least 10 s (no person, vehicle or animal), each with a model of its own.
- E+ learns from there until the first person, vehicle or animal comes, 30 s at most; then everything is frozen. A second run goes on
  learning to the end and serves to find causes only.

## Disk

124 GB of old working files deleted with the consent of the user: 205 GB free, before it 80. The second copy of CDnet
(`datasets/cdnet2014`) was equal to `datasets/dataset` byte for byte in all 40 videos; the code points to the copy that stayed (e49c2d5).

## Videos, chosen before any result

Empty is judged inside the part the ground truth looks at: in `boats` people walk on the bank outside it all the time. Parked cars that
never move belong to the scene. In `overpass`, `snowFall`, `turbulence0`, `turbulence1` and `turbulence3` somebody comes before the
marked part begins; learning ends there too, although nobody is asked about this object.

| video | empty from, s | length, s | E+ learns, s | objects after it |
|---|---|---|---|---|
| fountain01 | 0 | 22.6 | 22.6 | 7 |
| fountain02 | 0 | 21.9 | 21.9 | 8 |
| boats | 0 | 64.4 | 30 | 2 |
| canoe | 0 | 27.9 | 27.9 | 1 |
| overpass | 0 | 15.7 | 15.7 | 2 |
| fall | 33.5 | 15.3 | 15.3 | 27 |
| the street of the user, 21 min by day | 0 | 93.9 | 30 | 3 |
| blizzard | 74.7 | 26.8 | 26.8 | 8 |
| snowFall | 0 | 25.8 | 25.8 | 2 |
| wetSnow | 37.0 | 18.3 | 18.3 | 5 |
| backdoor | 13.2 | 32.3 | 30 | 4 |
| cubicle | 0 | 37.7 | 30 | 15 |
| busyBoulvard | 112.3 | 14.2 | 14.2 | 18 |
| streetCornerAtNight | 62.7 | 18.2 | 18.2 | 12 |
| boulevard | 14.5 | 11.9 | 11.9 | 24 |
| turbulence0 | 0 | 10.3 | 10.3 | 3 |
| turbulence1 | 8.0 | 14.8 | 14.8 | 7 |
| turbulence2 | 74.0 | 18.0 | 18.0 | 3 |
| turbulence3 | 29.7 | 12.3 | 12.3 | 14 |
| winterDriveway | 49.1 | 10.9 | 10.9 | 1 |
| office | 0 | 19.3 | 19.3 | 1 |
| pedestrians | 0 | 10.1 | 10.1 | 4 |

Out, no 10 s of empty scene: skating, bungalows, busStation (7.7 s), copyMachine, peopleInShade (9.0 s), bridgeEntry, fluidHighway,
tramStation, winterStreet, badminton, sidewalk, traffic (9.3 s), abandonedBox (9.4 s), sofa, tramstop, highway, PETS2006. Out, empty but
nobody comes after it: parking, streetLight, and a second recording of the street by night (2 h 14 min, looked through with a search for
motion and by eye: nobody passes, only reflections in the window).

## Gate

Two videos from their first picture, learning going on, false / missed: `fountain02` E+ 0 / 0, G 0 / 1; `wetSnow` E+ 0 / 0, G 2 / 0. The
same as in S22.

## Result

`python -m tools.acontrario real table`. False alerts are events: several alerts at one place within a second are one. An object is missed
when no alert ever showed it.

| scene | videos | objects | E+ false | E+ missed | G false | G missed |
|---|---|---|---|---|---|---|
| fountain | 2 | 15 | 3 | 0 | 6 | 2 |
| water | 2 | 3 | 0 | 0 | 0 | 0 |
| leaves | 3 | 32 | 5 | 0 | 3 | 0 |
| snow | 3 | 15 | 1 | 0 | 1 | 0 |
| shadows | 2 | 19 | 11 | 0 | 0 | 1 |
| night, headlights | 2 | 30 | 6 | 0 | 0 | 1 |
| shaking camera | 1 | 24 | 7 | 0 | 0 | 0 |
| hot air | 4 | 27 | 3 | 3 | 0 | 3 |
| things left, parking | 1 | 1 | 7 | 0 | 2 | 0 |
| usual | 2 | 5 | 1 | 0 | 0 | 0 |
| **sum** | **22** | **171** | **44** | **3** | **12** | **7** |

E+ when it goes on learning to the end: 24 false, 5 missed (the two more are `busyBoulvard` c27 and `turbulence3` c11).

| video | objects | E+ false | E+ missed | G false | G missed | E+ learned, s |
|---|---|---|---|---|---|---|
| fountain01 | 7 | 3 | 0 | 6 | 1 | 22.5 |
| fountain02 | 8 | 0 | 0 | 0 | 1 | 21.5 |
| boats | 2 | 0 | 0 | 0 | 0 | 29.5 |
| canoe | 1 | 0 | 0 | 0 | 0 | 27.5 |
| overpass | 2 | 0 | 0 | 2 | 0 | 15.5 |
| fall | 27 | 5 | 0 | 1 | 0 | 15.0 |
| the street of the user | 3 | 0 | 0 | 0 | 0 | 29.5 |
| blizzard | 8 | 0 | 0 | 0 | 0 | 26.5 |
| snowFall | 2 | 1 | 0 | 0 | 0 | 25.5 |
| wetSnow | 5 | 0 | 0 | 1 | 0 | 18.0 |
| backdoor | 4 | 1 | 0 | 0 | 0 | 29.5 |
| cubicle | 15 | 10 | 0 | 0 | 1 | 29.5 |
| busyBoulvard | 18 | 0 | 0 | 0 | 1 | 14.0 |
| streetCornerAtNight | 12 | 6 | 0 | 0 | 0 | 18.0 |
| boulevard | 24 | 7 | 0 | 0 | 0 | 11.5 |
| turbulence0 | 3 | 3 | 0 | 0 | 0 | 10.0 |
| turbulence1 | 7 | 0 | 3 | 0 | 3 | 14.5 |
| turbulence2 | 3 | 0 | 0 | 0 | 0 | 17.5 |
| turbulence3 | 14 | 0 | 0 | 0 | 0 | 12.0 |
| winterDriveway | 1 | 7 | 0 | 2 | 0 | 10.5 |
| office | 1 | 1 | 0 | 0 | 0 | 19.0 |
| pedestrians | 4 | 0 | 0 | 0 | 0 | 10.0 |

## Why E+ alerted for nothing

«Gone» = the run that goes on learning does not alert there.

| cause | events | where, second |
|---|---|---|
| had no time to learn (gone) | 22 | winterDriveway 69.9, 71.9 twice, 74.3, 74.8, 77.0, 78.3 and cubicle 60.6, 62.5, 226.7: sun and shade of trees; cubicle 40.7, 54.1, 110.1: weak light on a dark door; 183.5, 200.2: old place of a person; 228.9: soft shade of a person; streetCornerAtNight 91.6, 93.0, 98.8: headlights; fountain01 27.1, 35.8: the jet; snowFall 70.1: snow |
| the camera changes its exposure when a white vehicle passes | 7 | boulevard 27.9, 28.5, 40.3, 41.0, 41.8, 71.7, 76.7: grey of the pavement 174-184 in the empty stretch, 124-154 at the alerts |
| the first 5 s, no model yet, E+ is bare SuBSENSE | 4 | fall 36.3 twice, 36.7, 36.9: leaves |
| headlights on the road, further learning does not help | 3 | streetCornerAtNight 81.3 twice, 85.5 |
| hot air, further learning does not help | 3 | turbulence0 53.9, 87.9, 99.1 |
| the light changed | 2 | backdoor 27.9: sun; cubicle 115.3: a light went on behind a door |
| a contrario took noise it had seen for an object | 2 | fall 104.6: the same twig that alerted in the first seconds, x 1.13 over 0.81; fountain01 27.0: the jet, x 0.56 over 0.35 |
| old place of an object | 1 | office 22.1 |

In 28 of the 44 the history of noise was empty when the alert came (`m` 0) and CUSUM had nothing to compare with; in the other 16 it held 1 to
19 sights.

## What was missed

- E+ 3, all in `turbulence1`: c29 11x7 px and c30 10x8 px, the blob was smaller than 60 px; c26 15x8 px, the track broke. Neither SuBSENSE as a
  whole, nor a contrario, nor CUSUM lost an object. G shows none of the three.
- G 7: the same three, and `fountain01` c1 27x11 px, `fountain02` c11 43x20 px, `busyBoulvard` c24 28x21 px, `cubicle` c19 18x47 px. E+ shows these four.
- G false 12: fountain01 6 (jet), overpass 2 and fall 1 (leaves), winterDriveway 2 (sun and shade), wetSnow 1 (snow).

## How far this can be trusted

- G was tuned on most of these videos (S21), E+ on 7 of them. Only videos with an empty scene were taken, which helps E+.
- The pictures for the eye did not say whose alert they show, but the counts per video had been seen before, and in some videos only one of
  the two had any. 48 new events were judged: 46 false, 1 clear shadow of a person (`cubicle` 233.1 s), 1 car with the reflection of its
  headlights (`busyBoulvard` 135.1 s). Both belong to E+. Glow of headlights on the road ahead and soft shades stay false, as in S21.
- A picture waits 5 s before it is learned, so what came in the last 5 s before the freezing is not in the model, as in S22. With these 5 s
  learned too: 41 false, 3 missed.
- Learning for 30 s in the five videos where somebody passes before the marked part begins: the same 4 false and 3 missed as in the table.

## Tests

Full suite, 292 files in 20 parts, three at a time: 3208 tests, 2 skipped, 2 red: `test_25_hz_with_cpu_load_processes` and
`test_the_window_s_stop_reaches_the_tool`. Both measure time and passed when started alone afterwards (twice and three times).
