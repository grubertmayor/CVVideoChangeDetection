# S22 progress: SuBSENSE + a contrario + rank CUSUM + bare tracker

State for a restart. Spec: `docs/s22-acontrario-cusum-trial-prompt.md` (not in git). Code `tools/acontrario/`, tests `tests/test_acontrario_*.py`,
records `.bench/s22/` and the long videos `datasets/long/` (both git-ignored). Start commit: f011de6.

## State

- Gate: 1-5, 7-9 passed, 6 in the simpler form.
- Best setting (`work.BEST`): SuBSENSE as in our presets, blobs from 60 px, tracks live for 10 unseen frames, network axes that ignore
  light, c_f = 0.9 x the 95 % quantile of the noise (0.35 ... 2.5, 0.8 until there are 5 noise sights), CUSUM k 0.5, 1 in 50, from 30
  noise sights on, both as a veto.
- Work data: E+ 4 missed / 2 false, A 5 / 67, our program 11 / 8. All four targets met: GOAL, kept in round 19 with a stricter count.
- Frozen with commit 5c9c77a; after it only the sealed run: E+ 22 missed / 1 false of 450 objects, A 13 / 44, our program 22 / 3. Worse than on
  the work data in missed objects: target 1 is not met there, 2 and 3 are.
- Not built into the program; what is worth taking over is for the user to decide.

## Gates

| gate | result |
|---|---|
| 1 tail | passed: worst error 5.7e-14 for d = 1..16; r2 = 1e5, d = 6: -49979.05 |
| 2 p-value | passed: K = 1 equals chi2; K = 4, d = 3: ratio 1.00-1.52, median 1.05, never below the exact value |
| 3 learner | passed: unseen drawn data within 0.02 % of batch EM. Street, 12:15-13:30, not learned: ln likelihood 5 s -16.89, 15 s -16.43, 30 s -16.25, 1 min -16.13, 2 min -16.08, 4 min -16.18, 8 min -16.27, 11 min -16.16; share of cells with p <= 0.01: 0.0025-0.0032 |
| 4 NFA | passed: 1000 random cases; n = 20 on 80x60: 2.0 / 4.1 / 71.5 / 186 within 3 % |
| 5 CUSUM | passed: k = 0.5825; limits by an exact recursion, 1 in 20 000: 0.417 0.830 1.214 1.554 1.852 2.114 2.346 2.554 ... 4.503; mean run 307, delay 16.9 / 17.9, correlation 0.5 / 0.8: 82 / 46 |
| 6 score and rank | **simpler form**, see below |
| 7 learning not spoiled | passed: the same person every 15 s for 4 min on the street, 15 passes: the next one keeps 98 % of the score at full contrast, 99 % at half |
| 8 frame | passed: «our pipeline» equals the program's bench on fountain01 (5 false, 1 of 4 missed) and overpass (2 false, 0 of 2), same frames, same times; masks recorded anew equal the stored ones, 513 of 513. Bare row by hand on fountain01, frames 301-500: 12 alerts, the same 12 |
| 9 long videos, one clip | passed: 30 pictures of S and 30 of M looked at by eye, no object in the tiles of M. Alerts of row A within 0.5 s after a turn against the share of that time, 25 / 40: snow 3 % : 2.9 %, water 0 : 1.4 %, fountain 4.6 % : 9.6 % (25 / 80: snow 2 of 4, fountain 1 of 79). overpass, every alert of every row looked at: 7 false ones of A are leaves and water, B, D, E none; the man is found by all |

**Gate 6.** Hand-made features, sharing 9x9, K 48:

| | noise x, median / 95 % | objects x, 10 % / median | noise U, median | objects with U >= 0.95, first 5 s / whole stay |
|---|---|---|---|---|
| fountain01 | 0.27 / 0.62 | 0.24 / 0.43 | 0.56 | 0.78 / 0.80 |
| overpass | 0.24 / 0.60 | 1.42 / 3.99 | 0.31 | 0.99 / 0.46 |

- overpass: who stays longer than 5 s without going through becomes noise (rule 2.6), so the rank of the later pieces falls. Before
  that, which is when the alert comes, 99 % are above 0.95. The noise median is low because far cars behind the trees are in the history.
- fountain01: cars of 13 px before a row of parked cars look like the place. Three repairs: narrower sharing (5x5, 3x3, 1x1), other
  hand-made numbers (stronger colour, signed slopes, halves of the cell) and K 96, the network (x better: 55 % instead of 27 % of the
  objects above 95 % of the noise; U worse: 0.75 and 0.90 on overpass). None reaches 0.90. Hand-made ones stay, the network comes back as a round.

## Decisions

- No `if __name__ == '__main__'` in the modules: `ui/coverage.py` would have to list them and the window must not change.
- snowFall: the second half of the marked part has no answer («unknown» all over). Only the answered half is used: 95 s instead of 190.
- Free places for the mosaic: fountain 160x120, snow 160x97, water 160x64, the rest mirrored.
- The bare tracker joins blobs up to 160 px apart after 3 missed frames (its gate grows with the gap); the program's guard against
  that lives in `object_memory.py` and is not part of this trial.
- The street is a recording of the screen: at times the program itself writes a plate upper right and lower right («втрати ...», S21 knew
  the upper one). 18 of the 23 bare alerts in minutes 0-18 were these plates. Both places are painted over for good, as the clock was.
  What is left are three dark cars (frames 1409-1483, 4875-4939, 6710-6900), marked by eye and by difference to the median picture.
- Without the plates bare SuBSENSE has no false alert on the street and none on `boats` at 25 / 80. As the task says, one more video of
  the cause comes in: `baseline/highway` for branches (2 bare false alerts), `dynamicBackground/canoe` for water. The street and boats
  stay, at 15 / 40 they do alert.
- fountain01, highway: a track of less than 5 s is over before its noise is known, so the whole clip is «little noise» or has a history
  of real cars only. This is the price of short clips.

## ResNet-50 against the light features (offline)

VICReg weights (MIT licence), stages 1 and 2 at 256 x 256, PCA 24, K 128; one NFA out of both stages. 244 ms per picture against 9 (net)
and 1.5 (hand-made). 25 / 80. x of the noise and of the objects, share of the object sights above 95 % of the noise:

| | fountain01 noise 50 / 95 % | objects 50 % | above | overpass noise | objects | above | M, 5 min, noise |
|---|---|---|---|---|---|---|---|
| ResNet-50 | 0.43 / 0.88 | 1.58 | 0.73 | 0.32 / 0.70 | 4.21 | 0.99 | 0.69 / 1.63 |
| hand-made, K 48 | 0.27 / 0.62 | 0.45 | 0.23 | 0.22 / 0.61 | 4.22 | 0.99 | 0.37 / 1.22 |
| small network, K 48 | 0.19 / 0.54 | 0.46 | 0.43 | 0.10 / 0.41 | 2.38 | 0.92 | 0.22 / 0.84 |
| both light ones | 0.25 / 0.51 | 0.47 | 0.43 | 0.18 / 0.54 | 3.78 | 0.98 | 0.31 / 1.10 |

Row B: no false alert with any of them; fountain01 loses all 4 cars with any of them, because c_f stays 3 until 100 noise sights are known.

## Rounds

Missed / false in the sum over the seven causes, M and S clean and version 1 of the pasted objects (A there: 25 / 80 3 / 67, 25 / 40 1 / 130,
15 / 40 1 / 441). «Cheap» is fountain01, overpass, snowFall, cubicle, highway, M, S. Points are of the border of ~700 rules each.

| round | family | idea | before | after | decision |
|---|---|---|---|---|---|
| 0 | - | starting point, hand-made, 5 x median, C > 2 h, 15 / 40 | - | 16 / 51 | |
| 1 | c_f, rank history | fountain01 never gets 100 noise sights, so c_f stays 3; cubicle has the same median as the fountain and a tail 5-20 times larger: c_f = factor x 80 or 90 % quantile, from 20 sights on, first 1, down to 0.3 | 16 / 51 | 6 / 48, 10 / 11 | gain, kept |
| 2 | features | the small network instead of the hand-made numbers, 15 / 40 | 6 / 48 | 3 / 68, 4 / 53, 6 / 49; without cubicle 4 / 2 | gain (fountain, highway), kept |
| 3 | features | both, one NFA out of two grids | 4 / 53 | 5 / 51, 7 / 43 | no gain, back |
| 4 | features | hand-made, brightness counts a quarter: false sights in cubicle differ by 16 levels of brightness and 2-3 in all else, people by 8-11 in all else | 10 / 11 | 11 / 5, 6 / 42 | gain among the hand-made ones only, back |
| 5 | c_f | the product of p-values is small for every large blob (null value of x up to 0.7); Chernoff's bound of its tail instead, 15 / 40 | hand 10 / 11; net 4 / 53 | hand 10 / 8; net 5 / 49 | no gain beyond chance, back; stays as an option |
| 6 | features | axes of the network that ignore light (pictures in drawn soft light) | 3 / 68, 4 / 53 | 3 / 43, 4 / 39 | gain, kept |
| 7 | features | 4 and 6 together | 4 / 39 | 5 / 41 | no gain, back |
| 8 | sensitivity, smallest blob | 15 / 80, 25 / 40, 25 / 80; c_f from 5 noise sights on | 4 / 39 | 15 / 80 4 / 24; 25 / 40 4 / 9; 25 / 80 6 / 1 | gain, 25 kept |
| 9 | GMM, sharing | K 96, K 32, pull 2, sharing 5x5, variance + .1 and + 5, cheap set at 25 / 40 | 4 / 9, 7 / 8, 8 / 7 | K 96 4 / 10, 7 / 6; K 32 4 / 8, 5 / 7; pull 4 / 9, 7 / 7; 5x5 4 / 10, 5 / 8; + .1 4 / 10, 9 / 7; + 5 4 / 9, 8 / 7 | no gain beyond one alert, back |

From here on all three versions and the hands are in the sum (A there: 25 / 80 5 / 67, 25 / 60 4 / 90, 20 / 80 5 / 123).

| round | family | idea | before | after | decision |
|---|---|---|---|---|---|
| 10 | rank history | cars that come nearer grow faster than they move, so they never «went through» and filled the noise (highway 28 of 51 noise sights, cubicle 72): the way is measured by the smaller of the first and the present side | small set 6 / 1 | 4 / 2; all 7 / 3, 8 / 2 | gain (cubicle c19, highway c27), kept |
| 11 | sensitivity, smallest blob | 20 / 80 and 25 / 60 | 25 / 80: 7 / 3 | 20 / 80 7 / 16, 11 / 5; 25 / 60 6 / 6, 7 / 4, 9 / 2 | 20 worse; 60 px kept for round 12 |
| 12 | CUSUM | k .5 to .8, a false alarm in 50 to 20 000 sights, every 2nd and 4th sight, limits raised 1.5 times, soft factor 1 to 3 | 25 / 80 5 / 10 to 6 / 3; 25 / 60 6 / 6 | 25 / 80 5 / 8, 6 / 3; 25 / 60 4 / 5, 5 / 4, 6 / 3 (k .5, 1 in 50, veto) | gain with 60 px, kept. The soft form only costs false alerts |
| 13 | tracker | max_age 15 and 30 instead of 5, 25 / 80 | 5 / 8, 6 / 3, 7 / 2 | 15: 5 / 9, 6 / 5; 30: 5 / 10, 6 / 4, 7 / 2 | no gain, back |
| 14 | features | an earlier stage of the network, cells of 4, alone and with the other, small set | 4 / 2 | alone 6 / 5, 8 / 3; both 4 / 7, 5 / 3 | no gain, back |
| 15 | features | 8 or 16 axes; light may explain 10 % or 0.5 % of an axis instead of 2 %; K 96, cheap set at 25 / 60 | 12 axes 2 %: all 4 / 5, 5 / 4, 6 / 3 | 10 %: cheap 3 / 5, 4 / 3, 5 / 2, all 4 / 6, 5 / 3, 6 / 2; 0.5 % and 16 axes the same within one alert | one alert less: 10 % taken, no gain in the sense of section 6 |
| 16 | c_f | S: two objects stand exactly at the start limit of 1.0 whatever the learning time (x 0.93-1.0): start limit 0.8 | 5 / 3, time to peak on S 240 s | 5 / 3, 5 s; 0.9 the same, 0.7 one false alert more | gain in the learning time, kept |
| 17 | c_f, rank history | the live run (learning goes on while the objects pass) lost 20 of 108 objects on S, frozen 0, with the same x: in a calm street the 2 to 47 noise sights are pieces of the objects themselves, their 95 % quantile is 5.9. Upper bound of c_f 1.0 instead of 6, CUSUM from 50 noise sights on | 5 / 3, live S 20 + M 3 missed | 5 / 6, live S 1 + M 3 (from 100 noise sights on instead: 8 / 5, S 1) | gain in the live run, paid with 3 false alerts; kept for round 18 |
| 18 | tracker | max_age 30 (2 s) instead of 5: fewer pieces per object, so fewer of them in the noise; 15 the same way | 5 / 6, live S 1 + M 3 | 30: 5 / 1, live S 1 + M 3; 15: 5 / 8 | gain, kept: c_f = 0.9 x 95 % quantile, 0.35 to 1.25, CUSUM from 30 sights on |
| 19 | tracker, c_f | the review: with max_age 30 an old track hops over to the next person, who then counts as shown without an alert. Objects without an alert of their own: A 16, G 24, E+ 34. max_age 5, 8, 10, 15, 30 and the upper bound of c_f 1 to 6 again, only rules with no more such objects than A | 5 / 1, without own alert 34, live 4 | 5: 5 / 3, 14, live 12; 8: 4 / 7, 16, 3; 10: 4 / 2, 15, 9; 15 and 30: never 16 or fewer | max_age 10, c_f up to 2.5, CUSUM 1 in 50: stricter count, one object fewer, time to peak on M 30 s instead of 4 min; the live run on S loses 6 of 108 instead of 1 |

**End of the search: GOAL** after round 18, held in round 19 with the stricter count. Rounds 9, 14 and 15 brought nothing by themselves.
Never more than three rounds in a row without a gain (3 to 5). Every family was tried.

## Work data

False / missed with the setting of round 19 (`.bench/s22/full.py`; one name: `python -m tools.acontrario table ...`). A to F: blobs from
80 px, E+ from 60 px; E is the soft form (C > 2 h), E+ the veto the search ended on. Clips of the program's bench and S run live, M and
the pasted objects after 15 min of learning, frozen.

| false / missed                 | objects |       A |     A15 | A track 2 s |       B |       C |       D |       E |       F |       G |      A+ |      E+ | A 15/40 |      A0 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| dynamicBackground/fountain01   |       4 |   9 / 0 |   1 / 1 |   6 / 0 |   0 / 0 |   6 / 0 |   0 / 0 |   0 / 0 |   0 / 2 |   5 / 1 |  10 / 0 |   1 / 0 |  31 / 0 |  13 / 0 |
| dynamicBackground/overpass     |       2 |   7 / 0 |   4 / 1 |   7 / 0 |   0 / 0 |   6 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   2 / 0 |  10 / 0 |   0 / 0 |  40 / 0 |  12 / 0 |
| baseline/highway               |      18 |   2 / 2 |   0 / 3 |   2 / 2 |   0 / 2 |   2 / 2 |   0 / 2 |   0 / 2 |   0 / 3 |   0 / 3 |   1 / 2 |   0 / 2 |  24 / 1 |   3 / 2 |
| shadow/cubicle                 |      15 |  44 / 0 |  31 / 0 |  38 / 0 |   3 / 0 |  15 / 0 |   3 / 0 |   7 / 0 |   7 / 1 |   0 / 1 |  45 / 0 |   1 / 0 | 221 / 0 |  66 / 0 |
| dynamicBackground/boats        |       1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   1 / 0 |   0 / 0 |  29 / 0 |   3 / 0 |
| dynamicBackground/canoe        |       1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   3 / 0 |   0 / 0 |
| badWeather/snowFall            |       2 |   3 / 0 |   1 / 0 |   3 / 0 |   0 / 0 |   1 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   5 / 0 |   0 / 0 |  17 / 0 |   3 / 0 |
| S                              |       0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| M_clean                        |       0 |   2 / 0 |   0 / 0 |   3 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   1 / 0 |   7 / 0 |   0 / 0 |  76 / 0 |  14 / 0 |
| S_v1                           |      36 |   0 / 0 |   0 / 4 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 1 |   0 / 1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| M_v1                           |      36 |   3 / 1 |   0 / 5 |   2 / 1 |   0 / 2 |   1 / 2 |   0 / 2 |   0 / 2 |   0 / 2 |   0 / 3 |   5 / 1 |   0 / 1 |  64 / 0 |  10 / 1 |
| S_v2                           |      36 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 1 |
| M_v2                           |      36 |   4 / 1 |   0 / 3 |   3 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 2 |   0 / 1 |   9 / 1 |   0 / 1 |  61 / 1 |   9 / 1 |
| S_v3                           |      36 |   0 / 0 |   0 / 1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| M_v3                           |      36 |   1 / 0 |   0 / 5 |   3 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 1 |   1 / 1 |   3 / 0 |   0 / 0 |  64 / 0 |   4 / 0 |
| hand                           |      56 |   0 / 0 |   0 / 8 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 1 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| light                          |       0 | 663 / 0 | 317 / 0 | 523 / 0 | 318 / 0 | 459 / 0 | 316 / 0 | 316 / 0 | 187 / 0 |  55 / 0 | 568 / 0 | 322 / 0 | 544 / 0 | 423 / 0 |
| sum                            |     315 |  67 / 5 | 37 / 32 |  59 / 5 |   3 / 6 |  30 / 6 |   3 / 6 |   7 / 6 |  7 / 14 |  8 / 11 |  79 / 4 |   2 / 4 | 441 / 2 | 114 / 5 |

| | A | A15 | B | C | D | E | F | G | A+ | E+ | A 15/40 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| without an alert of their own, of 315 | 16 | 41 | 25 | 23 | 26 | 26 | 34 | 24 | 14 | 15 | 8 |
| delay median / p90, s | 0.40 / 2.47 | 1.27 / 3.92 | 0.47 / 2.95 | 0.47 / 2.71 | 0.47 / 2.97 | 0.47 / 2.96 | 0.93 / 3.47 | 0.80 / 2.67 | 0.40 / 2.20 | 0.47 / 2.67 | - |

- No night clip is in the work data; the night is `winterStreet` in the sealed part. «light» (drawn light) is counted apart.
- Targets: 1 met (CDnet 2 of at most 2, pasted 2 of 3, hands 0 of 0); 2 met (2 false of 67, on no video more than 2); 3 met (4 missed
  against 11, 2 false against 8); 4 met (time to peak on S 5 s; p95 below).
- Row E at 80 px does not meet target 1 (pasted 4 of 3): the 60 px are needed.
- B and D are equal, and so are B and E+ behind the sensitive masks: on top of a contrario CUSUM holds nothing back any more. Alone
  (C) it takes 67 down to 30.
- Missed by E+: highway c32 (car of 8 x 8 px, blob too small) and c34 (car of 15 x 5 px, not in the mask; nothing shows it, not even
  15 / 40), M_v1 s1_10 (person 10 x 28, contrast 0.3, the track broke), M_v2 s2_35 (person 6 x 17, contrast 0.3, blob too small; nothing
  shows it). Shown by A and lost by E+: nobody.
- Found by chance, boxes moved by 30 s, false alerts only: A 9 of 43 CDnet and 1 of 216 pasted objects, E+ 1 and 0.
- Versions 1 / 2 / 3: 1 / 1 / 0 missed.
- Neighbours, one value at a time: 4 to 6 missed, 1 to 8 false; worse with the 80 % quantile (4 / 16), a contrario from 20 or 50 noise
  sights on (8 / 1, 8 / 3), factor 1.25 (8 / 2), soft factor 1 (4 / 13).
- 13 824 rules: border 4 / 2, 6 / 1; the rule of section 5 proposes the setting that was chosen.
- Each video left out in turn: 5 missed, 15 false, 12 of them on `shadow/cubicle`; without it nothing tells how strict the limit must be.
- Live, minutes 0-15 of M while it learns: A 83 false alerts, E+ none, from the first minute on. Seconds without a model / little noise /
  everything: M 10 / 56 / 1014, cubicle 10 / 68 / 169, boats 5 / 56 / 165, fountain01 5 / 29 / 0, S 95 / 985 / 0 (its first blob comes after 95 s).
- Live against frozen, 216 pasted objects: live 9 missed (S 6, M 3), frozen 2. Live in the first half 2 of 112, in the second 7 of 104;
  their x is the same (1.81 / 1.61 against 1.83 / 1.65). Not x falls, c_f rises: in the calm street the few noise sights are pieces of
  the objects that passed.

**The 72 combinations** (sensitivity, smallest blob, factor of c_f, soft factor). Hand-made features, 3 / 4 / 5 x median, missed / false:

| SuBSENSE / blob | bare | 1 x h | 1.2 x h | 1.5 x h | 2 x h |
|---|---|---|---|---|---|
| 25 / 80 | 5 / 67 | 33 / 7, 33 / 7, 33 / 7 | 34 / 7, 35 / 7, 35 / 7 | 34 / 6, 35 / 6, 36 / 6 | 34 / 5, 35 / 5, 37 / 5 |
| 25 / 40 | 2 / 135 | 31 / 20, 31 / 20, 31 / 20 | 33 / 17, 33 / 17, 33 / 17 | 33 / 14, 33 / 14, 33 / 14 | 33 / 12, 33 / 12, 33 / 12 |
| 20 / 80 | 5 / 123 | 31 / 23, 31 / 23, 31 / 23 | 32 / 21, 32 / 21, 32 / 21 | 32 / 17, 32 / 17, 33 / 17 | 32 / 13, 32 / 13, 34 / 13 |
| 20 / 40 | 2 / 222 | 31 / 39, 31 / 39, 31 / 39 | 32 / 27, 32 / 27, 32 / 27 | 32 / 26, 32 / 26, 32 / 26 | 32 / 23, 32 / 23, 32 / 23 |
| 15 / 80 | 5 / 225 | 28 / 54, 28 / 54, 28 / 54 | 29 / 41, 29 / 41, 29 / 41 | 29 / 35, 29 / 35, 29 / 35 | 30 / 32, 30 / 32, 30 / 32 |
| 15 / 40 | 2 / 441 | 22 / 94, 22 / 94, 22 / 94 | 23 / 71, 23 / 71, 23 / 71 | 26 / 61, 26 / 61, 26 / 61 | 29 / 51, 29 / 51, 29 / 51 |

Border: 22 / 94 (15/40 x3 1h), 23 / 71 (15/40 x3 1.2h), 26 / 61 (15/40 x3 1.5h), 28 / 54 (15/80 x3 1h), 29 / 35 (15/80 x3 1.5h), 30 / 32 (15/80 x3 2h), 31 / 20 (25/40 x3 1h), 32 / 13 (20/80 x3 2h), 33 / 7 (25/80 x3 1h), 34 / 5 (25/80 x3 2h).

Network axes, 0.7 / 0.9 / 1.1 x the 95 % quantile:

| SuBSENSE / blob | bare | 1 x h | 1.2 x h | 1.5 x h | 2 x h |
|---|---|---|---|---|---|
| 25 / 80 | 5 / 59 | 6 / 12, 6 / 11, 6 / 11 | 6 / 10, 6 / 9, 6 / 9 | 6 / 10, 6 / 8, 7 / 8 | 6 / 9, 6 / 7, 7 / 7 |
| 25 / 40 | 2 / 123 | 4 / 23, 5 / 23, 5 / 23 | 4 / 20, 5 / 20, 5 / 19 | 4 / 19, 5 / 19, 5 / 18 | 4 / 14, 5 / 14, 6 / 14 |
| 20 / 80 | 5 / 103 | 6 / 27, 6 / 25, 6 / 24 | 6 / 26, 6 / 24, 6 / 23 | 6 / 26, 6 / 24, 6 / 23 | 6 / 25, 6 / 21, 6 / 18 |
| 20 / 40 | 2 / 189 | 3 / 50, 3 / 50, 3 / 49 | 3 / 43, 3 / 42, 3 / 40 | 3 / 38, 3 / 34, 3 / 29 | 3 / 35, 3 / 30, 3 / 25 |
| 15 / 80 | 5 / 187 | 5 / 47, 5 / 47, 5 / 48 | 5 / 42, 5 / 40, 5 / 41 | 5 / 35, 5 / 32, 6 / 33 | 5 / 33, 5 / 30, 6 / 31 |
| 15 / 40 | 2 / 396 | 2 / 130, 2 / 130, 2 / 130 | 2 / 112, 2 / 110, 2 / 108 | 2 / 102, 2 / 98, 2 / 93 | 3 / 100, 3 / 96, 3 / 87 |

Border: 2 / 93 (15/40 x1.1 1.5h), 3 / 25 (20/40 x1.1 2h), 4 / 14 (25/40 x0.7 2h), 6 / 7 (25/80 x0.9 2h).

## Load

5 min at real speed with the final setting, learner as a process of its own (2 cores, 4 threads; `python -m tools.acontrario load S`):

| | detector p95 alone | with the learner | learner, share of one core |
|---|---|---|---|
| S | 30.4 ms | 31.3 ms | 1 % |
| M | 29.1 ms | 32.6 ms | 1 % |

SuBSENSE itself is 24.0-26.1 ms of it (median); in frames with blobs the features take up to 3.6 ms and the score 0.6 ms (p95 on M). A first
run of S with the learner gave p95 48.1 ms: the last sealed clip was still being recorded beside it and SuBSENSE itself was slower
(30.5 ms median). Both are below 50 ms.

## Learning time

Frozen after so many seconds, exam of minutes 15-18, versions 1-3, 108 objects each; the worst of three begins up to 4 min. Missed / false:

| learned | 5 s | 15 s | 30 s | 1 min | 2 min | 4 min | 8 min | 15 min | time to peak |
|---|---|---|---|---|---|---|---|---|---|
| S, E+ | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 5 s |
| M, E+ | 4 / 0 | 5 / 0 | 2 / 0 | 2 / 0 | 2 / 0 | 2 / 0 | 2 / 0 | 2 / 0 | 30 s |
| M, headroom | 1.17 | 1.34 | 1.75 | 2.19 | 2.51 | 2.59 | 2.56 | 2.59 | |
| M, noise median | 0.52 | 0.30 | 0.22 | 0.17 | 0.18 | 0.18 | 0.18 | 0.20 | |
| S, E as the task starts | 40 / 0 | 37 / 0 | 33 / 0 | 27 / 0 | 25 / 0 | 24 / 0 | 21 / 0 | 19 / 0 | 15 min |
| M, E as the task starts | 39 / 0 | 40 / 0 | 37 / 0 | 29 / 0 | 13 / 0 | 12 / 0 | 9 / 0 | 9 / 0 | 8 min |

- S says little: it is so calm that bare SuBSENSE has no false alert and no noise sight in the clean piece, so there is no headroom to
  measure, and c_f stays at its first value of 0.8. Its 5 s only mean that nobody is lost, not that the scene is known.
- M by tile, x of the noise in the clean piece, 95 % after 5 s / 30 s / 2 min / 15 min: snow 0.70 / 0.57 / 0.68 / 0.85, water
  0.28 / 0.20 / 0.20 / 0.19, fountain 0.71 / 0.52 / 0.54 / 0.50; branches have no sight at all. No false alert in any tile at any time.
  Missed are in the fountain (s1_10, s2_35; up to 15 s also s3_03) and once in the snow (s1_18 at 15 s).
- What made it shorter: a start limit of c_f until 5 noise sights are known instead of 100, the quantile instead of the median, the
  network axes that ignore light; round 19 took M from 4 min to 30 s.

## Sealed run

Once, with commit 5c9c77a, nothing changed afterwards (`python -m tools.acontrario sealed`). Versions 1-3 and the clean pieces count
minutes 18-20, versions 4 and 5 minutes 15-20. Nobody passes on the street in minutes 18-20 (looked at by eye before the run, after the
setting was frozen). False / missed:

| false / missed                 | objects |       A |       E |      E+ |       G |
|---|---|---|---|---|---|
| dynamicBackground/fall         |      27 |  31 / 0 |   1 / 0 |   1 / 0 |   0 / 0 |
| dynamicBackground/fountain02   |       8 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 1 |
| badWeather/wetSnow             |      10 |   6 / 0 |   0 / 0 |   0 / 0 |   2 / 0 |
| nightVideos/winterStreet       |      21 |   3 / 0 |   0 / 0 |   0 / 0 |   1 / 0 |
| S_clean_sealed                 |       0 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| M_clean_sealed                 |       0 |   4 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| S_v1_sealed                    |      24 |   0 / 1 |   0 / 2 |   0 / 1 |   0 / 1 |
| M_v1_sealed                    |      24 |   4 / 1 |   0 / 2 |   0 / 2 |   1 / 2 |
| S_v2_sealed                    |      24 |   0 / 0 |   0 / 0 |   0 / 0 |   0 / 0 |
| M_v2_sealed                    |      24 |   2 / 0 |   0 / 2 |   0 / 1 |   0 / 1 |
| S_v3_sealed                    |      24 |   0 / 1 |   0 / 1 |   0 / 1 |   0 / 2 |
| M_v3_sealed                    |      24 |   3 / 2 |   0 / 3 |   0 / 2 |   0 / 2 |
| S_v4_sealed                    |      60 |   0 / 2 |   0 / 3 |   0 / 1 |   0 / 2 |
| M_v4_sealed                    |      60 |   6 / 2 |   0 / 6 |   0 / 5 |   1 / 4 |
| S_v5_sealed                    |      60 |   0 / 2 |   0 / 2 |   0 / 2 |   0 / 3 |
| M_v5_sealed                    |      60 |   5 / 2 |   0 / 6 |   0 / 7 |   0 / 4 |
| sum                            |     450 | 44 / 13 |  1 / 27 |  1 / 22 |  3 / 22 |

| | A | E | E+ | G |
|---|---|---|---|---|
| missed, CDnet of 66 | 0 | 0 | 0 | 1 |
| missed, pasted on S of 192 | 6 | 8 | 5 | 8 |
| missed, pasted on M of 192 | 7 | 19 | 17 | 13 |
| without an alert of their own, of 450 | 47 | 75 | 64 | 65 |
| delay median / p90, s | 0.53 / 2.52 | 0.53 / 3.44 | 0.53 / 3.10 | 1.00 / 3.64 |
| night, `winterStreet`, false / missed of 21 | 3 / 0 | 0 / 0 | 0 / 0 | 1 / 0 |

**Worse than on the work data.** E+ misses 22 of 450 (4.9 %), on the work data 4 of 315 (1.3 %); bare SuBSENSE 2.9 % and 1.6 %. Target 1
(no more missed than A) is not met: 10 objects more on the mosaic, one fewer on the street. Target 2 is met (1 false of 44), target 3 too (22 missed
against 22, 1 false against 3). On the street, on the four check videos and at night it holds.

Why the 22 are missed, first step that lost them:

- a contrario, 15: M_v1 s1_44, M_v2 s2_37, M_v3 s3_50 s3_51, M_v4 s4_30 s4_39 s4_41 s4_58, M_v5 s5_00 s5_19 s5_20 s5_35 s5_46 s5_56, S_v5 s5_20
- blob too small, 5: S_v1 and M_v1 s1_59, S_v3 s3_51, S_v5 and M_v5 s5_23
- the track broke, 2: S_v4 s4_30, M_v4 s4_31

21 are people 5 to 17 px wide, 15 of them at contrast 0.3; the other is a truck at contrast 0.3 (M_v5 s5_19). 10 are missed by every
one of the four rows; 11 are shown by bare SuBSENSE and held back by a contrario, one (S_v4 s4_30) by our program only. Of the 13 that A
misses E+ shows two.

The only false alert: leaves before the sky (`fall`, frame 1542). On the work data the two are an office door that opens to a lit room
(`cubicle`, frame 1730) and a jet of the fountain that falls apart (`fountain01`, frame 406).

Live, the whole 20 minutes without freezing, 384 pasted objects: 42 missed (S 26 of 192, M 16 of 192), frozen 22 (S 5, M 17); no false alert
in either. First half of the piece 11 of 126, second 31 of 258. The score of the objects does not fall (median 1.86 and 1.98, frozen
1.90 and 2.05): nobody is learned by the model. The limit rises: on the calm street the history of noise consists of pieces of the people
who passed. This is the weakest point of the method as it stands.
