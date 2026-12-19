# S10 UI progress (U7–U10)

Plan: `docs/s10_ui_prompt.md`. Branch `feature/robot-control`. One commit per item; after each: tests, screenshots in
`docs/ui_screens/U<n>_*.png`, this file updated.

| Item | State | Commit | Notes |
| --- | --- | --- | --- |
| U0–U6 | done | de855c7 … 732ee2a | see the U4–U6 report |
| U7 video recording | done | (this commit) suite 2041 before the review fixes: 4 env-only (3 git outside repo, 1 settings cross-talk; pass in repo); review fixes: unique name per recording, encoder failure stops + journals | ui/recording.py, Налаштування → Вивід, «Запис відео», record.video action |
| U8a Журнал | todo | | filters, search, «лише мої дії», flap episodes, runs list, «Звіт поїздки» |
| U8b Налаштування | todo | | Перевірка відео, Вивід, Конфіденційність, Файли, Сервіс |
| U8c Детектор | todo | | camera for detection, presets, pause, alarm, gallery, metrics table, section reset |
| U9 docs | todo | | docs/ui_guide.md, user guide |
| U10 coverage + E2E + teleop period under load | todo | | 100 % coverage test, E2E offscreen, p50/p95/max send period |

## Decisions / deviations (for the report)

- U7 recording settings live in QSettings (like the HUD), not PARAM_SPECS: they do not touch the detector pipeline.

## Measurements (for the report)

