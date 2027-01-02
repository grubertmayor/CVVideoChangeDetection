# S22 progress: SuBSENSE + a contrario + rank CUSUM + bare tracker

State for a restart. Spec: `docs/s22-acontrario-cusum-trial-prompt.md` (not in git). Code `tools/acontrario/`, tests `tests/test_acontrario_*.py`,
records `.bench/s22/` and the long videos `datasets/long/` (both git-ignored). Start commit: f011de6.

## State

- Gate: 1-5, 7-9 passed, 6 in the simpler form.
- Best setting (`work.BEST`): SuBSENSE 25, blobs from 60 px, tracks live for 30 unseen frames, network axes that ignore light,
  c_f = 0.9 x the 95 % quantile of the noise (0.35 ... 1.25, 0.8 until there are 5 noise sights), CUSUM k 0.5, 1 in 1000, from 30 noise
  sights on, both as a veto.
- Work data: E+ 5 missed / 1 false, A 5 / 67, our program 11 / 8. All four targets met: GOAL after round 18.
- Next: the tables of section 5, review, then the sealed run.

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

**End of the search: GOAL** after round 18, held in round 19 with the stricter count. Never more than three rounds in a row without a gain (3 to 5). Every family was
tried. Around the final setting (one value changed at a time) the sum stays within 5-7 missed / 1-3 false, except for c_f from the 80 or
90 % quantile (5 / 11, 5 / 5) and from 10 noise sights on (9 / 1: fountain01 has hardly any).
Each video left out in turn when the thresholds are chosen: 5 missed, 13 false, 11 of them on `shadow/cubicle`: without it nothing in the
work data tells how strict the limit has to be.

## Load

5 min at real speed, SuBSENSE 25, blobs from 60 px, learner as a process of its own (2 cores, 4 threads):

| | detector p95 alone | with the learner | learner, share of one core |
|---|---|---|---|
| S | 31.0 ms | 34.1 ms | 1 % |
| M | 33.2 ms | 39.3 ms | 3 % |

SuBSENSE itself is 24.6-26.9 ms of it (median), features 3.5 ms and score 0.6 ms in frames with blobs.

## Learning time

Frozen after so many seconds, exam of minutes 15-18, versions 1-3, 108 objects each; the worst of three begins up to 4 min. Missed / false:

| learned | 5 s | 15 s | 30 s | 1 min | 2 min | 4 min | 8 min | 15 min | time to peak |
|---|---|---|---|---|---|---|---|---|---|
| S, E+ | 1 / 0 | 1 / 0 | 1 / 0 | 1 / 0 | 1 / 0 | 1 / 0 | 1 / 0 | 1 / 0 | 5 s |
| M, E+ | 4 / 0 | 5 / 0 | 2 / 1 | 2 / 1 | 4 / 0 | 2 / 0 | 2 / 0 | 2 / 0 | 4 min |
| S, E as the task starts | 40 / 0 | 37 / 0 | 33 / 0 | 27 / 0 | 25 / 0 | 24 / 0 | 21 / 0 | 19 / 0 | 15 min |
| M, E as the task starts | 39 / 0 | 40 / 0 | 37 / 0 | 29 / 0 | 13 / 0 | 12 / 0 | 9 / 0 | 9 / 0 | 8 min |

S is calm: bare SuBSENSE has no false alert in these three minutes, so S shows only how soon objects are found.
