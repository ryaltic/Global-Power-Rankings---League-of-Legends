# results

Model scores, appended by `Elo Model.ipynb`. Lower is better for both metrics.

| File | What it holds |
|---|---|
| `model_comparison_periods.csv` | **Current format.** One row per model × period × subset, test periods only. Written by `elo.save_results()` when `SAVE = True`. |
| `model_comparison.csv` | Older format (test B only, all games). Kept as history; nothing writes to it any more. |

Columns in `model_comparison_periods.csv`:

- `model`, `settings`: name and settings of the run (`k` = K factor, `b` = blue bonus, `reg`/`rk` = region K, `rf` = off-season regression, `bk` = adaptive blue K, `im` = international multiplier)
- `period`: `test_A` = 2026-01-01 to 2026-07-19, `test_B` = from 2026-07-20 (2024 = burn-in, 2025 = train; neither is saved)
- `subset`: `all` games, or `intl` = international events without regional finals
- `brier_score`, `log_loss_score`, `n_games`, `run_date`

Rows are appended, so the same model can appear more than once (one per run date).
Reference: coin flip log loss = 0.6931.
