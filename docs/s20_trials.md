# S20: trials of the comparator network

The number: share of the noise tracks that fall away while 99 % of the tracks with an object stay, mean of day and night, out of
fold (every video judged by a network that did not learn from it). «Learned» is the same number on the videos the network
learned from: a large gap means it learned the videos by heart. Every trial is one line, the failed ones too.

Commands: `python -m tools.comparator.train <name> --set ...` (the settings are in the column «what»; all others as in `DEFAULTS`).

## The samples

69 013 looks from 36 learning videos (32 by day, 4 at night), both models, both levels. Tracks to keep: 1 786 by day, 117 at
night; noise: 2 327 and 97; mixed (judged by nobody): 3 118 and 549. The night has fewer than 300 tracks to keep: one threshold
for day and night. 16 000 made samples. 5 folds by video, `python -m tools.comparator.videos`.

## The bar: simple comparison, no network

| what | mean | day | night | over videos 5-95 % |
|---|---|---|---|---|
| mean difference under the mask | 40.6 % | 4.8 % | 76.3 % | |
| correlation under the mask | 20.7 % | 9.5 % | 32.0 % | |
| logistic regression: difference, two correlations, share of the mask | 39.5 % | 5.9 % | 73.2 % | 23.5-46.9 % |

## Rounds 1 to 3

Round 1 is a to g: only the new layers learn, the encoder is frozen. Round 2 is t20 and tf: the encoder's upper layers learn too. All
others are the free search of round 3. Seed 0 and the first split, if nothing else is said. «Folds 0 and 1» are a screening: compare
them with each other, not with the runs on all five folds.

| name | what | unseen: mean (day, night) | learned: mean (day, night) | over videos 5-95 % | decision |
|---|---|---|---|---|---|
| a | no mask at all, plain mean, no map loss | 11.3% (6.1%, 16.5%) | 54.1% (37.1%, 71.2%) | 0.2%-47.0% | the mask is needed |
| b | + mask as a channel | 12.1% (7.6%, 16.5%) | 58.2% (39.5%, 77.0%) | 0.2%-49.3% | nothing by itself |
| c | + votes weighted by the mask | 17.7% (10.7%, 24.7%) | 61.8% (50.3%, 73.4%) | 5.2%-50.7% | helps: +6 |
| d | + map loss | 28.5% (10.7%, 46.4%) | 66.5% (46.9%, 86.1%) | 18.0%-53.6% | helps: +11 |
| e | + `sharp=2`: strong votes count more | 41.9% (17.9%, 66.0%) | 67.2% (45.2%, 89.2%) | 31.4%-54.0% | helps: +13 |
| f | as e, grid 6x6 instead of 12x12 | 43.3% (17.6%, 69.1%) | 62.6% (41.2%, 84.1%) | 30.1%-57.6% | equal to e, learns 3.5 times faster and has a smaller gap: cheap trials use it |
| g | as e, with the picture 0.3 s ago | 34.7% (17.8%, 51.5%) | 69.8% (54.0%, 85.5%) | 28.5%-56.8% | no gain by day, worse at night, learns the videos by heart: dropped |
| w20 | f, looks of 2.0 x the box instead of 1.5 x, 9 made kinds | 36.3% (17.9%, 54.6%) | 63.8% (48.7%, 78.8%) | 27.3%-50.1% | no gain by day |
| w20_s4 | w20, `sharp=4` | 38.3% (18.8%, 57.7%) | 62.3% (46.1%, 78.5%) | 28.4%-49.1% | no gain by day |
| o20 | w20, only the mask inside the candidate's own box votes | 36.9% (18.0%, 55.7%) | 63.4% (47.9%, 79.0%) | 27.3%-49.4% | no change in the number; kept, because it is right |
| o20_d | o20, dropout 0.4, weight decay 0.1 | 33.9% (15.3%, 52.6%) | 59.6% (39.6%, 79.7%) | 25.1%-50.9% | smaller gap, not better on unseen |
| o20_n | o20, width 32 | 36.4% (17.1%, 55.7%) | 57.7% (40.8%, 74.6%) | 25.8%-51.9% | equal: the head is not the limit |
| o20_f | o20, focal loss 2 (12 epochs) | 27.9% (13.6%, 42.3%) | 56.1% (36.5%, 75.6%) | 15.7%-42.8% | worse |
| o20_m3 | o20, map loss x 3 (12 epochs) | 30.3% (13.1%, 47.4%) | 55.0% (35.3%, 74.6%) | 22.4%-45.4% | worse |
| t20 | round 2: o20, the encoder's upper layers learn too (1e-4), 8 epochs | 36.6% (28.9%, 44.3%) | 72.6% (57.0%, 88.2%) | 25.7%-60.0% | helps by day: +11 |
| tf | round 2: f, the encoder's upper layers learn too | 44.9% (25.9%, 63.9%) | 66.1% (49.8%, 82.4%) | 33.6%-61.0% | helps by day: +8; best mean |
| f_l | f, half of the noise from tracks seen 8 times and more | 44.8% (17.5%, 72.2%) | 62.0% (39.2%, 84.7%) | 34.2%-58.0% | +1.5, within the spread of seeds |
| f_s1 | f, second seed | 44.2% (18.4%, 70.1%) | 64.7% (44.2%, 85.2%) | 31.0%-57.0% | spread between seeds: about 1 |
| f_h4 | f, 4 heads, their mean counts (10 epochs) | 38.6% (15.4%, 61.9%) | 56.7% (31.8%, 81.6%) | 24.6%-56.5% | worse: dropped |
| f_ema | f, running average of the weights 0.998 (10 epochs) | 35.7% (13.7%, 57.7%) | 52.7% (27.3%, 78.2%) | 28.1%-52.3% | worse: dropped |
| f8 | f, 8 changed copies per look instead of 4 | 43.8% (17.5%, 70.1%) | 61.3% (39.2%, 83.5%) | 33.7%-58.7% | equal: a frozen encoder does not need more |
| tf8d | tf8, dropout 0.4, weight decay 0.1; folds 0 and 1 | 52.7% (27.6%, 77.8%) | 57.2% (35.0%, 79.5%) | 35.7%-77.3% | no gain: the gap is closed already |
| s20 | one network for both pictures and the mask, every layer learns (`kind=stack`), 10 epochs; folds 0 and 1 | 24.6% (19.6%, 29.6%) | 88.3% (81.7%, 95.0%) | 14.0%-75.8% | better at 90-98% kept, worse at 99%: dropped, though it needs 3.3 ms per look instead of 5.3 |
| tf8r | tf8, learns harder (rate 1e-3, encoder 3e-4, 8 epochs); folds 0 and 1 | 48.2% (33.4%, 63.0%) | 69.7% (56.6%, 82.9%) | 24.9%-71.1% | worse: the gap opens again |
| t208r | t208, learns harder; folds 0 and 1 | 40.6% (25.7%, 55.6%) | 73.6% (64.3%, 82.9%) | 16.0%-73.5% | worse, the same way |
| tf8w | tf8r with a larger head: width 128, 2 layers; folds 0 and 1 | 40.3% (25.1%, 55.6%) | 74.0% (61.4%, 86.6%) | 23.7%-68.0% | worse: a larger network only learns the videos by heart |
| tf8l | tf8, half of the noise from tracks seen 8 times and more; folds 0 and 1 | 49.7% (29.1%, 70.4%) | 57.9% (35.3%, 80.4%) | 35.5%-74.1% | no gain |
| t208d | t208, dropout 0.4, weight decay 0.1; folds 0 and 1 | 47.4% (24.4%, 70.4%) | 68.9% (47.0%, 90.8%) | 39.4%-70.2% | no gain; seven trials in a row without one: the search ends here |
| tf8 | tf, 8 changed copies, 6 epochs, all folds | 43.1% (24.3%, 61.9%) | 62.4% (42.4%, 82.4%) | 24.6%-59.6% | equal to tf; on folds 0 and 1 it closed the gap from 14 to 4 points |
| t208 | t20, 8 changed copies, 6 epochs, all folds | 36.3% (25.1%, 47.4%) | 66.4% (51.0%, 81.7%) | 27.0%-56.2% | equal to t20 |
| tf8m | tf8, 40% made samples instead of 25%, all folds | 37.9% (22.3%, 53.6%) | 60.3% (37.1%, 83.4%) | 29.4%-58.6% | not better |
| f_p1 | f on the second split (related places together) | 34.1% (15.7%, 52.6%) | 65.2% (46.8%, 83.6%) | 16.7%-56.8% | the stricter number |
| tf_p1 | tf on the second split | 39.7% (20.7%, 58.8%) | 69.7% (55.2%, 84.2%) | 33.8%-57.2% | best there too: the final candidate |
| tf8_p1 | tf8 on the second split | 32.5% (16.6%, 48.5%) | 62.1% (44.8%, 79.4%) | 25.1%-56.0% | below tf |
| t208_p1 | t208 on the second split | 32.6% (17.9%, 47.4%) | 67.4% (54.4%, 80.4%) | 26.5%-48.4% | below tf |
| tf_s1 | tf, second seed | 50.0% (28.9%, 71.1%) | 68.4% (51.6%, 85.2%) | 41.6%-60.8% | spread between seeds of a learning encoder: 5 points |
| tf_h1 | tf, learned from one half of the videos of every fold | 28.1% (21.1%, 35.1%) | 79.1% (70.4%, 87.8%) | 18.0%-58.4% | far below all videos |
| tf_h2 | tf, learned from the other half | 22.2% (16.6%, 27.8%) | 83.2% (73.9%, 92.5%) | 12.9%-45.1% | the same: see «Half of the videos» |

**Leak check by a fresh reviewer (after round 2, before the last runs).** No exam video, hand, light clip or sorted look in learning, thresholds or numbers; every fold network learned from exactly the videos outside its fold. Repaired: videos that look like the same place or the same storm (sidewalk, tramstop, abandonedBox; boats, canoe, overpass; blizzard, snowFall) lie in different folds of the first split. That split stays, or its runs could not be compared; the second split keeps them together, so its number is the stricter one and decides. Also repaired: made samples are counted as unseen only when their sprite is unseen too, the measuring in alerts takes the network by what the run itself kept, the exam refuses to run twice. Beside the headline stands the number with the threshold taken from the other four folds.

## In terms of alerts, out of fold (step 7)

`tf`, each clip with the network of the fold that did not learn from it; 36 clips, SuBSENSE and GSOC, Simple and OC-SORT; the same stored masks before and after.

| rule below the lower threshold | false alerts | missed objects | time to alert, median |
|---|---|---|---|
| none (the present program) | 194 | 136 of 1372 | 0.60 s |
| never an alert while the score stays low | 187 | 136 | 0.60 s |
| twice the way | 190 | 136 | 0.60 s |
| twice the way, and half the way above the upper threshold | 190 | 136 | 0.60 s |

Chosen: never. The upper threshold lies so high (5.2; 0.2% of the objects reach it) that it does nothing. Why so little: the noise that falls away is mostly seen once or twice and would not have alerted; of the 68 noise tracks that do alert only 3 lie below the threshold. 109 of the 194 come from two thermal videos, reflections of people in a wall and a floor and warm traces, which look like people.

## Fixed before the exam (2027-01-01, 07:10)

Network `tf`: looks of 1.5 x the box, 6x6 votes, width 64, `sharp=2`, map loss 1, encoder's upper layers at 1e-4, the rest at 5e-4, 8 epochs, 4 changed copies, seed 0; `final` learned from all 36 videos. Lower threshold -2.408 (99% of the tracks to keep, out of fold), one for day and night, because the night has 117 tracks to keep and not 300. Upper threshold 5.250: not used. Rule: no alert while the median of the last three looks is below the lower threshold. Nothing of it changes after the exam.

## The exam (step 8, once, 2027-01-01)

`final.onnx` of `tf` on 9 videos that no network had seen, thresholds and rule as fixed above.

| part | tracks to keep | kept | noise | away |
|---|---|---|---|---|
| all 9 | 434 | 98.4% | 776 | 11.1% |
| day | 250 | 99.2% | 726 | 7.7% |
| night | 184 | 97.3% | 50 | 60.0% |
| the 5 old videos | 280 | 98.2% | 395 | 14.7% |
| the 4 new ones | 154 | 98.7% | 381 | 7.3% |
| lower than 16 px | 113 | 97.3% | 558 | 12.4% |
| 16-40 px | 184 | 97.8% | 196 | 7.7% |
| higher | 137 | 100.0% | 22 | 9.1% |
| cameraJitter/traffic (perhaps the road of baseline/highway) | 29 | 93.1% | 343 | 5.8% |
| nightVideos/bridgeEntry (light like winterStreet) | 12 | 83.3% | 24 | 87.5% |

| in alerts (9 clips, both models, both trackers) | before | with the network |
|---|---|---|
| false alerts | 54 | 54 |
| missed objects | 31 of 656 | 31 of 656 |
| time to alert, median | 0.60 s | 0.60 s |

Hands of `obvious_bench`: 56 of 56 above the lower threshold with SuBSENSE and with GSOC (lowest -0.64 and -1.40, the threshold is -2.41). Its light and shadow clips: 0 of 63 alerts would fall away. The user's own sorted looks, for information only: 50 of 54 objects above the threshold, 2 of 5 pieces of noise below it.

## Second seed in alerts, out of fold

`tf_s1`, rule «never»: 194 -> 184 false, 136 -> 136 missed. So out of fold the small gain repeats (4-5%); in the exam there is none.

## Half of the videos against all (asked by the user)

`tf` learned from one half of the learning videos of every fold, judged on the same unseen videos.

| learned from | unseen: mean (day, night) | learned |
|---|---|---|
| all | 44.9% (25.9%, 63.9%), second seed 50.0% (28.9%, 71.1%) | 66.1%, 68.4% |
| one half | 28.1% (21.1%, 35.1%) | 79.1% |
| the other half | 22.2% (16.6%, 27.8%) | 83.2% |

Twice the videos bring about 22 points, far more than the spread between seeds (5), and the gap between learned and unseen shrinks from 51-61 to 18-21 points. No other trial of the free search came near that: new videos will still help, other networks hardly.

## Time of a look

`final.onnx`, i5-6200U, otherwise idle, 1000 looks, the whole process held on one core: 2.3 ms median, 3.2 p95 through OpenVINO in `cv2.dnn`; 5.4 and 7.2-8.4 by OpenCV's own way, which would miss the 5 ms. Without that limit OpenVINO takes two threads and 2.2 ms. Cutting and normalising the look costs 1.7 ms more. Largest difference from PyTorch over 500 samples: 1.1e-4.

## Decision (step 9)

| goal | out of fold | exam | reached |
|---|---|---|---|
| at least 40% of the noise away by day at 99% kept | 25.9% (second seed 28.9%, second split 20.7%) | 7.7% | no |
| at least a third fewer false alerts | 194 -> 187 (-4%) | 54 -> 54 (0%) | no |
| not one more missed object | 136 -> 136 | 31 -> 31 | yes |
| at least 54 of 56 hands kept | | 56 and 56 | yes |
| at most 5 ms per look | 2.3 ms, p95 3.2 (one core, idle PC) | | yes |

Not built in. The table asks for fewer false alerts out of fold and in the exam; in the exam nothing changed, so not even the row «built in, but off» holds. The program is as it was.

Why, in plain words (read off the numbers of step 7 and the sheets; not measured by a trial of its own):
- The threshold has to keep 99% of the objects. The hardest hundredth are pieces of large objects that the background seems to have learned already, strips at the edge of the picture, somebody dark in the dark: there «now» and «empty» hardly differ. They pull the threshold so low that only the easy noise lies below it.
- The easy noise lives for a frame or two and never alerted. What does alert today is reflections of people, warm traces, water, leaves: new things with a shape of their own, and that is just what the network was taught to look for.
- More learning, a larger network and other made samples only taught it the known videos by heart.

The sheets of the 30 worst mistakes of each kind: `screenshots/s20/tf_noise_taken_for_object.png`, `tf_object_taken_for_noise.png`. Noise taken for an object: reflections, warm traces and passing people's shine 8, water 6, leaves 4, sunlight at a door or a wall 5, snow 2, others 5. Objects taken for noise: a piece of something large that hardly differs from «empty» 14; a strip at the edge 4; dark on dark 5; nothing marked in the look that is shown (85 or 170 in the ground truth) 4; others 3. Counted by eye; no clearly wrong ground truth among them.
