# S21: the false alerts we really have (branch feature/s21-false-alerts)

Task: `docs/s21-real-false-alerts-prompt.md`. Base: `master` 61e0b12. Everything is counted in alerts, over SuBSENSE and GSOC, Simple and
OC-SORT, on the stored masks of S20, so chance in the models cannot look like a gain.

## 1. Catalogue

`python -m tools.false_alerts run|table|compare|strips`. 32 work videos (the 36 of S20 without the 4 thermal ones), present program:
78 false alerts = 40 events, 128 of 1280 objects missed. The runs give the numbers of S20 to the alert.

| cause, by eye | events | alerts | proofs | videos |
|---|---|---|---|---|
| sun or cloud | 8 | 14 | large 3, shrink 9, growth 2 | shadow/backdoor, shadow/cubicle |
| water | 7 | 21 | motion 21 | dynamicBackground/fountain01 |
| shade of a person | 6 | 9 | growth 3, shrink 3, motion 3 | shadow/copyMachine, shadow/cubicle |
| snow | 4 | 10 | motion 8, shrink 2 | badWeather/wetSnow |
| old place of an object | 4 | 8 | entered 2, growth 2, shrink 2, large 2 | baseline/office, shadow/copyMachine |
| headlight glow | 4 | 6 | large 4, growth 1, motion 1 | nightVideos/fluidHighway, streetCornerAtNight, winterStreet |
| a track that hops | 2 | 2 | large 1, motion 1 | badWeather/skating, dynamicBackground/boats |
| leaves | 2 | 4 | growth 2, motion 2 | dynamicBackground/overpass |
| shimmer of hot air | 2 | 3 | shrink 2, growth 1 | turbulence/turbulence0 |
| shaking camera | 1 | 1 | motion 1 | cameraJitter/boulevard |

- The rule for shadows (50 in the ground truth) took out none of the 78: the ground truth of `copyMachine` and `backdoor` has no 50 at all.
  The six «shade of a person» are soft shades on a wall and a box while people are in the picture. By the letter of the task only the rule
  allows a shadow, so they stay **false**; the safer way, it makes the goal harder and not easier.
- No reflection was clear enough to be allowed.
- `streetCornerAtNight` 443 is the light of a car on the road ahead of it, the car is in the picture: left false (in doubt).
- Two tracks hop: the proof was earned by something large or moving, the alert came on a small patch elsewhere.

His street (20 minutes of his own camera): 13 alerts with GSOC, 4 with SuBSENSE, the same in both trackers. By eye **none is false**: 4 events
are cars, 10 events of GSOC are the plate with numbers that the program itself draws on the recorded screen. So the cars have to stay and
nothing can be won there. The marks of that recording stay on this PC.

## 2. What is asked before an alert

`second_look.py`, behind the proof of motion, for both trackers; rule 6 in `object_memory.py`. Never a veto.

1. **Does anything change there?** The blob against the same place 0.4 s ago, without the smooth part of the difference («fine change»,
   brightness levels). Below 2.5 levels and with the whole change below 5: the picture stands still (old place, sun the model dissolves).
   Below 7 levels and below 40 % of the detail of both pictures: a shade. Then a change of the size is no proof at all and a motion needs
   twice the way. This is stricter than the «twice the way» of the task: a box that dissolves passes twice the change of its size at once.
   `large` and `entered` are asked too (12 of the 78 came that way): refused only when the fine change is below 2.5 and below 15 % of the detail.
   They are compared with the picture before the blob came, when that is older than 0.4 s.
2. **Is the proof still true?** A raw track keeps its proof as long as it lives. A track that hopped to a place its last box does not touch,
   and not on its own way, is not believed for 0.4 s unless it proves itself there; one that is left where nothing changes has to prove
   itself by what it does now, unless it was proven by being large or by coming in through the edge.
3. **Does something always stir there?** Built, tested, **off** (`second_look_restless` = 0), see below.

Off in the night presets, as the rules of S16: by night it removed none of the 6 false alerts, and with the map of
restless places two cars were lost there.

## 3. Ideas, each alone (trackers replayed on the stored masks, 28 day videos)

| idea | false alerts | events | lost | later by > 1 s | decision |
|---|---|---|---|---|---|
| present program | 72 | 36 | | | |
| 1 the picture stands still | 50 | 25 | 0 | 0 | **on** |
| - without the question to `large` / `entered` | | +2 (office, cubicle) | 0 | 0 | so the question stays |
| B restless place alone, three times the way | 56 | 32 | 0 | 1 (1.27 s) | built, off: 3 of the 4 events are one fountain |
| 1 + B | 38 | 22 | 0 | 1 | |
| C the proof is still true, with 1 | 44 | 20 | 0 | 1 (3.67 s) | **on**: 5 events in 4 videos |
| A newness, n < 9 and n < 14 | 76 of 78 | 39 of 40 | 0 | 0 | dropped: one event |
| A newness, n < 20 | 76 of 78 | 39 of 40 | 2 | 1 (2.33 s) | dropped |

Dropped on the way: twice the way for everything (4 objects lost, water stays); the look of the blob travels with the box (cars and water
alike); a map of the lit cells (cars look like water); light without an edge as a reason for doubt (it took one blurred hand of the 56 for
light); pieces of people do not count as unrest (nothing gained); the old proof always has to hold for now (5 objects lost).
D (optical flow) was not needed, the goal was reached before it.

Decisions taken without asking: the tests go through the trackers, the object memory and the shared processor with boxes drawn by hand; the
map of restless places stays in the code behind a value that is off, because it is better on water and worse in the time to alert.

## 4. What the review of the diff found

Four defects, each shown by a test that failed first, all corrected (2002a81, 2595391):

| found | what would have happened |
|---|---|
| the proof of a large object was spent when it stood still | somebody large who stops where an object was lost a moment ago: no alert |
| every step without a touch was a hop | a thin runner, or anybody at a low frame rate: no alert as long as they run |
| large objects were compared with the picture of 0.4 s ago | at 5 fps that picture shows them already: no alert |
| `compare` did not notice a missing run without objects | an unfinished run of the street would have looked like a gain |

The corrections gave back one event (two alerts of `copyMachine`, old places of a person, proof `large`): 24 -> 25 of 40. Kept so: a missed
object is worse than a false alert. The table of section 3 was measured before them.

## 5. What the benches found

`room_bench` found a fifth defect: an arm that comes in within 0.2 s and **stands** was held back for good (`edge_0`, `edge_1`, SuBSENSE). The
model forgets the arm after 2 s, its box shrinks over a still picture, exactly as an old place does. So the place is compared with the
empty scene the program keeps anyway (f134809): where the share of changed detail is above 0.87 (and the fine change above 5), hardly
anything of the scene is left, somebody stands there, and no question is asked. Over 15 work videos the doubts at the false alerts had a share of
0.16 to 0.85; the doubts above that (0.89 to 0.99, such as the bags on `sofa`) were at no false alert, and the arm has 0.995. 0.87 lies
between. It cost no event. A small object with a pattern of its own
before a place with detail stays in doubt (share about 0.7): by this number it cannot be told from an old place.

`edge_0` alerts again on the same frame as before. `edge_1` is chance in the model: 10 repeats each, found 2 times with the rule, once without.

## 6. The numbers that decide (the program as merged, stored masks, rule off -> on)

| what | before | after |
|---|---|---|
| false alerts, 32 work videos, 4 pairs | 78 | **52** |
| false events | 40 | **25** (-37.5 %) |
| missed objects of 1280 | 128 | 128; **lost by name 0**, won 0 |
| objects without an alert of their own, shown in the box of another one | | 8 more, 1 fewer |
| time to alert, median / p90 | 0.54 / 2.61 s | 0.53 / 2.53 s |
| later by more than 1 s | | `baseline/highway` c19, GSOC OC-SORT: 1.5 -> 5.2 s |
| hands, every pair | 56 / 56 | 56 / 56, none later by a frame; 258 -> 247 alerts |
| `room_bench` edge (24), found: SuBSENSE Simple, OC-SORT, GSOC both | 23, 24, 24 | 23, 23, 24 (the difference is `edge_1`, chance) |
| `track_bench --full`, 200 runs | | every number the same |
| `obvious_bench --what light,light_room`, alerts | 820 | 813: fewer, but hardly; all of it shade of leaves |
| his street, SuBSENSE / GSOC | 4 / 13 | 4 / 13, the same alerts on the same frames |
| added per frame, p50 / p95 | | 0.07 / 0.13 ms, see section 10 |

The 8 objects without an own alert: 5 cars on `baseline/highway` with OC-SORT, 2 on `cameraJitter/boulevard`, 1 in `badWeather/blizzard`. Each was
inside the box of an object that had alerted, so the alarm was already sounding.

| cause | events before | after | alerts before | after |
|---|---|---|---|---|
| sun or cloud | 8 | 1 | 14 | 2 |
| water | 7 | 7 | 21 | 21 |
| shade of a person | 6 | 5 | 9 | 7 |
| snow | 4 | 3 | 10 | 8 |
| old place of an object | 4 | 2 | 8 | 3 |
| headlight glow (rule off by night) | 4 | 4 | 6 | 6 |
| a track that hops | 2 | 0 | 2 | 0 |
| leaves | 2 | 2 | 4 | 4 |
| shimmer of hot air | 2 | 1 | 3 | 1 |
| shaking camera | 1 | 0 | 1 | 0 |

The gain comes from 9 videos; the largest part from one: `shadow/cubicle` 7 -> 1 events. Without that video 33 -> 24 (-27 %).

**The threshold with each video left out** (28 day videos, replayed trackers, before the correction of section 5): `second_look_still` 1.5 / 2 / 2.5 /
3 / 4 leaves 22 / 21 / 21 / 20 / 20 events of 36 and loses no object at any value. Chosen without the video in question it is 3.0 in 27 of 28
cases and 2.5 once; the events on the videos left out add up to 21. So the value hardly matters between 2 and 4; 2.5 stays, the more careful one.

**F, the shaking videos** with the real model, `wind_stabilization` off -> on: `badminton` and `sidewalk` no false alert and nothing missed either way;
`boulevard` with GSOC 0 -> 3 false alerts and 0 -> 3 cars missed (c30, c31, c33), with SuBSENSE the same. It stays off.

## 7. The check, once (8 videos never looked at before, settings fixed at f134809)

| | before | after |
|---|---|---|
| false alerts, 4 pairs | 54 | 53 |
| false events | 37 | 37 |
| missed of 648 | 31 | 31; lost by name 0, won 0 |
| objects without an alert of their own, shown in the box of another one | | 3 more |
| time to alert, median / p90 | 0.60 / 1.64 s | 0.56 / 1.64 s |

**Not worse, and hardly better.** 29 of the 37 events are one video, `dynamicBackground/fall`: branches in the wind before the lens, where the picture
really changes, so the question «does anything change there?» has nothing to hold back. The other 8 are `baseline/pedestrians` 2,
`intermittentObjectMotion/winterDriveway` 2, `nightVideos` 4. The check videos hold next to no old places, sun or shade on walls, which is what
the second look is good at. So: the gain of section 6 is real where such places are, and nothing is to be expected of it against leaves.

By the table of the task (no object lost, a third fewer in the work set, the check not worse) it is built in and **on**. Nothing was changed
after this run.

## 8. The eight rows of `track_bench --real`, once

Fresh masks of the real model; the same masks with the rule off and on. 26 clips, 178 events by day, 203 by night; missed / no own alert / false:

| | off | on |
|---|---|---|
| SuBSENSE · Simple, day | 7 / 44 / 16 | 7 / 44 / **12** |
| SuBSENSE · Simple, night | 1 / 90 / 6 | the same, off by night |
| SuBSENSE · OC-SORT, day | 6 / 38 / 18 | 6 / 41 / **14** |
| SuBSENSE · OC-SORT, night | 1 / 103 / 4 | the same |
| GSOC · Simple, day | 8 / 48 / 38 | 8 / 49 / **30** |
| GSOC · Simple, night | 58 / 139 / 2 | the same |
| GSOC · OC-SORT, day | 8 / 54 / 40 | 8 / 56 / **32** |
| GSOC · OC-SORT, night | 57 / 133 / 0 | the same |
| sum | 146 / 649 / 124 | 146 / 654 / **100** |

No object is lost by name and none won; `baseline/highway` c19 (GSOC · OC-SORT) alerts 3.7 s later, the same one as in section 6.

## 9. The full suite

3065 tests in 34 parts: two halves, one process each, had grown beyond 4 GB each after 20 minutes. Four were red, none about the second look:

- `test_ui_inventory`: the console tools of S20 had no decision (red on `master` too), and `false_alerts` of S21; they have one now.
- `test_opt_stage3_blobs`: chance in GSOC; the stage may choose the distance 18, the list in the test did not hold it.
- `test_aux_send`, the swept slider: chance, on `master` too (3 of 60). The last value is now always sent; 30 of 30 green.
- `test_teleop_e2e`, 25 Hz under load: other measurements ran at the same time. Alone 4 of 4 green, here and on `master`.

## 10. Time per frame, alone on the computer, one thread, the model included

| clip, p95 in ms | SuBSENSE off | on | GSOC off | on | the second look itself, p50 / p95 |
|---|---|---|---|---|---|
| `shadow/cubicle` | 50.8 | 47.4 | 30.9 | 31.2 | 0.07 / 0.12 |
| `dynamicBackground/fountain01` | 53.9 | 49.4 | 33.2 | 36.0 | 0.07 / 0.13 |
| `nightVideos/busyBoulvard`, switched on by hand | **58.4** | **57.6** | 37.6 | 37.8 | 0.07 / 0.62 |

What it adds is far below the 3 ms; the rest of the difference between off and on is chance. SuBSENSE is above its limit of 50 ms on the busiest
night clip, and was before this task: the rule is off there by the presets and adds nothing to it. Left as it is, outside this task.

## 11. Open

- Leaves and water that really move: 9 events of the work set, 29 of the check set. The restless place (`second_look_restless` 0.6) takes part of the
  water, for a price in time. What is missing is a question about the kind of motion (idea D, to and fro), or a picture of the object.
- Headlights by night: 4 events. The rule gained nothing there.
- Old places that were proven by being large (`copyMachine` 748, 1419): given back on purpose, see section 4.
- Found by the second review after the check, so not changed: the comparison with the empty scene does not ask whether that place was ever seen empty
  (`ShadowFilter.unseen`). If the filter for shadows or the cleaning of the mask is switched on while somebody stands in the picture, their old place may
  alert once when they leave, as it did before S21. No object can be lost by it.

