# S22 progress: SuBSENSE + a contrario + rank CUSUM + bare tracker

State for a restart. Spec: `docs/s22-acontrario-cusum-trial-prompt.md` (not in git). Code `tools/acontrario/`, tests `tests/test_acontrario_*.py`,
records `.bench/s22/` and the long videos `datasets/long/` (both git-ignored). Start commit: f011de6.

## State

- Gate: 1-5, 7-9 passed, 6 in the simpler form.
- Best setting: SuBSENSE 25 / 80, network axes that ignore light, c_f = 90 % quantile of the noise (0.6 ... 6, first 1, from 5 noise sights).
- Rounds: see the table below.
- Next: GMM and sharing, CUSUM, tracker values; then versions 2 and 3, hands, light, 20 / 40 and 20 / 80.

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
