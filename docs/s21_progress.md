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
