# CVVideoChangeDetection

Real-time RTSP surveillance (Python, OpenCV, PySide6, pybgs). Goal: alert as fast as possible when a NEW MOVING object
appears on a dynamic background, with minimal false alarms. Once alerted, an object that stops and dissolves into the
background is irrelevant. Live RTSP is primary; video files are secondary. A missed real event is worse than a duplicate alert.

Pipeline: capture -> corrupt-frame filter -> downscale (320/640, start form) -> ROI ignore zones -> stabilization/exposure
-> blur -> subtractor (MOG2 / GSOC / SuBSENSE / legacy) -> morphology -> blob merge + filters -> tracker (simple / OC-SORT)
-> motion confirmation -> alert (banner, sound, screenshots).

Communicate with the user (questions, reports) in Ukrainian; code, comments and commit messages stay in English.

## Priorities

- Algorithm priority: SuBSENSE, then GSOC, then MOG2. Report SuBSENSE and GSOC results first; choose and justify defaults
  for them first.
- Speed budgets (p95 per frame at 15 FPS, all optimization stages and the final choice): SuBSENSE: the WHOLE pipeline
  (model + morphology + blobs + tracker + alerts) <= 50 ms, hard limit, no separate target; GSOC: target 30 ms, never
  above 40 ms.
- Primary mode: live RTSP. Webcam and video files are secondary: they must keep working (no regressions), but do not
  optimize or tune for them.
- The legacy algorithm (FrameProcessor, 'cvvideochange') is scheduled for removal: do not extend it.

## Environment

- Run everything (app, tests, evals) with `bgslibrary\.pixi\envs\default\python.exe` (Python 3.12, pybgs, OpenCV 4.13).
- Import `mkl_compat` before numpy in every entry point; otherwise pixi MKL crashes with 0xc06d007f. `tests/__init__.py` does it for tests.
- Tests: `python -m unittest discover tests`, with `QT_QPA_PLATFORM=offscreen`. Tests subclass `tests.WatchdogTestCase` (90 s watchdog); a hang is a bug.
- Evaluation: `python -m tools.make_eval_clips`, then
  `python -m tools.eval_events eval_clips eval_clips\labels.json --algorithms mog2,gsoc,subsense`.
  Clips are synthetic: adopt a threshold as default only with evidence beyond them. MOG2 is deterministic; GSOC varies between runs.

## Workflow per task

1. One task at a time, in the given order.
2. Write the test first; it must go red on the old code (tdd skill).
3. Fix until green. Keep assertions at full strength.
4. Run the full suite; it must show no NEW failures vs the baseline.
5. Run the code-review skill on the diff; address findings.
6. Commit (see Git), push the branch.

Rules:
- Report measured numbers only. When a change alters unrequested behavior, say so with before/after numbers.
- Handle errors explicitly and log them rate-limited (never bare `except Exception: pass`).
- Keep dependencies light. Change the Qt UI incrementally, never wholesale.
- Settings keys stay backward compatible: old saved settings must load.

## Git

- Work on `feature/p0-tracking-and-alerts`. Robot-control work lives on `feature/robot-control`.
- Never commit to master, force-push, use `--no-verify`, or change git config.
- One commit per task item. Stage by explicit path only (never `git add -A`, `.`, or `commit -a`); check `git diff --staged --stat` first.
- Conventional Commits: `type(scope): summary` (<= 72 chars); body gives what/why, test names, suite result.
- Push after each task. No PR or tag unless asked.
- User-owned, never stage or modify: `readme.md`, `bgslibrary` (submodule), `frameguard_params2.json`,
  `_claude/`, `auto.crt`, `auto.key`.
- `screenshots/` and `*.avi` are untracked local outputs (ignored); never add them.

## Parameter policy

Every setting affecting accuracy, false alarms, latency or speed is registered in `params.py` `PARAM_SPECS` with:
- a UI control in the section matching `PIPELINE_ORDER`;
- a tooltip: what it does, effect of increasing/decreasing, generated range and default, units;
- a NEW marker for new keys, `[ПРИПУЩЕННЯ]` for guessed values;
- save/load together with the other settings.

A task that adds a setting is done only when all of this holds. Keep old settings unless the task says to remove them.

## Product decisions (do not revert)

- RTSP transport TCP/UDP is chosen strictly in the GUI; no automatic fallback; on failure, only a hint to try the other one.
- Alerts come from the tracker: the banner shows confirmed track ids while the tracker keeps them (`max_age` in frames);
  `alert_cooldown_s` default 0.1.
- Sound plays until the user presses the button; a new object restarts it.
- Motion confirmation is the statistical test in `motion_confirmer.py`.
- `blob_merge_distance` default 16; `min_area_px` is in PROCESSING pixels (no source scaling; default 80). Old saved `min_area` (source pixels) is converted once on load.

## Report format (forwarded to a reviewer)

Plain-text tables, no screenshots. Per task:
- commits (hash + message);
- tests failing before / passing after;
- full suite result and time;
- measured numbers before/after;
- new or changed settings with their tooltips;
- anything not validated;
- `git status --short`.
