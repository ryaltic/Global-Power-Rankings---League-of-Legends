"""Elo model, scoring and ranking helpers for the global LoL power ranking.

Used by `Elo Model.ipynb`. The model runs game by game in date order; the
period helpers only decide which games are scored.
"""
import os

import numpy as np
import pandas as pd
from sklearn.metrics import brier_score_loss, log_loss


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

GAMES_SQL = """
    SELECT g.game_id, g.match_id, g.game_num, g.datetime_utc, t.tournament_id, t.league, t.year,
           r.region AS event_region, t.is_playoffs, m.best_of, g.blue_team_id, g.red_team_id, g.winner_id,
           (g.winner_id = g.blue_team_id) AS blue_win,
           g.side_selection_team_id, g.first_pick_team_id, g.patch, m.is_fearless,
           COALESCE(hb.home_region, hbl.home_region) AS blue_home,
           COALESCE(hr.home_region, hrl.home_region) AS red_home
    FROM games g
    JOIN matches m ON m.match_id = g.match_id
    JOIN tournaments t ON t.tournament_id = m.tournament_id
    JOIN region_map r ON r.league = t.league AND r.year = t.year
    LEFT JOIN team_home_region hb ON hb.team_id = g.blue_team_id AND hb.year = t.year
    LEFT JOIN team_home_region hr ON hr.team_id = g.red_team_id AND hr.year = t.year
    LEFT JOIN team_home_region_latest hbl ON hbl.team_id = g.blue_team_id
    LEFT JOIN team_home_region_latest hrl ON hrl.team_id = g.red_team_id
    WHERE g.winner_id IS NOT NULL
      AND NOT COALESCE(m.is_forfeit, FALSE)
      AND NOT COALESCE(m.is_nullified, FALSE)
    ORDER BY g.datetime_utc, g.match_id, g.game_num
"""

CONTINUITY_SQL = """
    SELECT team_id, year, continuity, source_team_id, n_from_source
    FROM team_season_continuity
"""

def load_games(con):
    """One row per played game, in date order, with both teams' home regions."""
    games = con.execute(GAMES_SQL).df()
    assert games['blue_home'].notna().all() and games['red_home'].notna().all(), "team without a home region"
    return games

RIOT_GPR_SQL = """
    SELECT team_id, date_calculated AS date, gpr_score, riot_elo, gpr_rank
    FROM riot_gpr
    WHERE team_id IS NOT NULL
"""


def load_riot_gpr(con):
    """Riot's GPR history: one row per team per snapshot (about every 10 days)."""
    return con.execute(RIOT_GPR_SQL).df()


def load_continuity(con):
    """(team_id, year) -> (continuity, source_team_id, n_from_source). continuity is NaN if the team didn't play the year before."""
    df = con.execute(CONTINUITY_SQL).df()
    assert len(df) > 0, "team_season_continuity is empty: run the Clean Layer first"
    return {(r.team_id, r.year): (r.continuity, r.source_team_id, r.n_from_source)
            for r in df.itertuples(index=False)}

def is_cross_region_event(df):
    """International events, minus regional finals (one region only, filed under Worlds)."""
    return (df['event_region'] == 'International') & ~df['tournament_id'].str.contains('Regional Finals', na=False)


def intl_only(df):
    return df[is_cross_region_event(df)].copy()


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

class EloModel:
    def __init__(self, k_factor=20, base_rating=1500, blue_bonus=0, intl_multi=1,
                 region_k=0, regress_frac=0, blue_k=0, patch_k=0, fp_bonus=0, fp_k=0):
        self.k_factor = k_factor
        self.base_rating = base_rating
        self.ratings = {}
        self.blue_bonus = blue_bonus      # current blue bonus; changes over time when blue_k > 0
        self.blue_k = blue_k
        self.intl_multi = intl_multi
        self.region_k = region_k
        self.region_offset = {}
        self.regress_frac = regress_frac
        self.patch_k = patch_k
        self.patch_bonus = {}             # patch -> extra blue bonus on that patch (on top of blue_bonus)
        self.last_patch = None
        self.fp_bonus = fp_bonus
        self.fp_k = fp_k

    def regress(self):
        """Pull every team rating part of the way back to the base (start of a new year)."""
        for team, rating in self.ratings.items():
            self.ratings[team] = self.base_rating + (1 - self.regress_frac) * (rating - self.base_rating)

    def regress_team(self, team, frac):
        """Pull one team's rating `frac` of the way back to the base."""
        if team in self.ratings:
            self.ratings[team] = self.base_rating + (1 - frac) * (self.ratings[team] - self.base_rating)

    def get_offset(self, region):
        return self.region_offset.get(region, 0)

    def get_ratings(self, team):
        return self.ratings.get(team, self.base_rating)

    def get_patch_bonus(self, patch):
        """Extra blue bonus for this patch. A new patch starts from the most recently played patch's value."""
        if patch is None or pd.isna(patch):
            return self.patch_bonus.get(self.last_patch, 0)
        if patch not in self.patch_bonus:
            self.patch_bonus[patch] = self.patch_bonus.get(self.last_patch, 0)
        self.last_patch = patch
        return self.patch_bonus[patch]

    def expected_score(self, rating_a, rating_b, bonus=0):
        adj_a = rating_a + self.blue_bonus + bonus
        return 1 / (1 + 10 ** ((rating_b - adj_a) / 400))

    def predict(self, blue_team_id, red_team_id, blue_home, red_home, patch=None, blue_fp = None):
        fp_sign = {True: 1, False: -1}.get(blue_fp, 0)
        r_blue = self.get_ratings(blue_team_id) + self.get_offset(blue_home)
        r_red = self.get_ratings(red_team_id) + self.get_offset(red_home)
        return self.expected_score(r_blue, r_red, bonus = self.get_patch_bonus(patch) + fp_sign * self.fp_bonus)

    def update(self, blue_team_id, red_team_id, blue_win, is_intl=False, blue_home=None, red_home=None, patch=None, blue_fp = None):
        k = self.k_factor * self.intl_multi if is_intl else self.k_factor

        fp_sign = {True: 1, False: -1}.get(blue_fp, 0)

        r_blue = self.get_ratings(blue_team_id)
        r_red = self.get_ratings(red_team_id)

        exp_blue = self.predict(blue_team_id, red_team_id, blue_home, red_home, patch, blue_fp)
        exp_red = 1 - exp_blue

        if blue_win == True:
            actual_blue, actual_red = 1.0, 0.0
        elif blue_win == False:
            actual_blue, actual_red = 0.0, 1.0
        else:
            actual_blue, actual_red = 0.5, 0.5

        # region offsets: only cross-region games
        if blue_home != red_home:
            self.region_offset[blue_home] = self.get_offset(blue_home) + self.region_k * (actual_blue - exp_blue)
            self.region_offset[red_home] = self.get_offset(red_home) + self.region_k * (actual_red - exp_red)

        # adaptive blue bonus: moves toward the observed blue result
        self.blue_bonus = self.blue_bonus + self.blue_k * (actual_blue - exp_blue)

        if patch is not None and not pd.isna(patch):
            self.patch_bonus[patch] += self.patch_k * (actual_blue - exp_blue)

        self.fp_bonus += self.fp_k * fp_sign * (actual_blue - exp_blue)

        self.ratings[blue_team_id] = r_blue + k * (actual_blue - exp_blue)
        self.ratings[red_team_id] = r_red + k * (actual_red - exp_red)


def run_elo(games, k_factor=20, blue_bonus=0, intl_multi=1, region_k=0, regress_frac=0, blue_k=0, patch_k=0, fp_bonus=0, fp_k=0,
            continuity=None, rf_full=None, rf_new=None, inherit_min=None):
    """Run the model over `games` in order. Returns (games with predictions, fitted model).

    continuity: dict from load_continuity. If given, each team is regressed at its first game of the year
    instead of at the year boundary, by rf_new + (rf_full - rf_new) * continuity
    (rf_full: kept all five starters, rf_new: kept none). Teams without a continuity value use regress_frac.
    Without it, every team is regressed by regress_frac at the year boundary (old behaviour).
    inherit_min (continuity mode only): a team with no rating yet whose opening lineup has at least this many
    players from one team of the year before (rebrand / slot sale) starts from that team's rating, then is
    regressed with continuity n_from_source / 5. None = off (starts at base_rating).

    Adds: blue_win_prob (before the game), blue_rating / red_rating (team ratings after the game),
    blue_offset / red_offset (region offsets after the game),
    blue_bonus_after (total blue bonus on that game's patch after the game: blue_bonus + patch bonus).
    """
    df = games.copy()
    model = EloModel(k_factor=k_factor, blue_bonus=blue_bonus, intl_multi=intl_multi,
                     region_k=region_k, regress_frac=regress_frac, blue_k=blue_k, patch_k=patch_k, fp_bonus=fp_bonus, fp_k=fp_k)
    intl_flags = is_cross_region_event(df).to_numpy()

    probs, blue_ratings, red_ratings, blue_offsets, red_offsets, bonus_hist, fp_hist = [], [], [], [], [], [], []
    prev_year = None
    last_year = {}        # team -> last year it played (continuity mode)
    before_regress = {}   # team -> rating just before its latest first-game regression

    def regress_at_first_game(team, year):
        """Continuity mode: regress a team once per year boundary it crossed since its last game."""
        cont, source, n_source = continuity.get((team, year), (np.nan, None, 0))
        if (inherit_min is not None and team not in model.ratings and pd.isna(cont)
                and pd.notna(n_source) and n_source >= inherit_min and source in model.ratings):
            # rebrand / slot sale: start from the source team's end-of-last-year rating
            src = before_regress[source] if last_year.get(source) == year else model.ratings[source]
            model.ratings[team] = src
            model.regress_team(team, rf_new + (rf_full - rf_new) * n_source / 5)
            return
        gap = year - last_year.get(team, year)
        if gap <= 0:
            return
        for _ in range(gap - 1):   # years the team didn't play at all
            model.regress_team(team, regress_frac)
        before_regress[team] = model.get_ratings(team)
        frac = regress_frac if pd.isna(cont) else rf_new + (rf_full - rf_new) * cont
        model.regress_team(team, frac)

    for row, is_intl in zip(df.itertuples(), intl_flags):
        if continuity is None:
            if prev_year is not None and row.year != prev_year:
                model.regress()
        else:
            for team in (row.blue_team_id, row.red_team_id):
                regress_at_first_game(team, row.year)
                last_year[team] = row.year
        prev_year = row.year

        blue_fp = None if pd.isna(row.first_pick_team_id) else row.first_pick_team_id == row.blue_team_id

        probs.append(model.predict(row.blue_team_id, row.red_team_id, row.blue_home, row.red_home, row.patch, blue_fp))

        model.update(blue_team_id=row.blue_team_id, red_team_id=row.red_team_id, blue_win=row.blue_win,
                     is_intl=bool(is_intl), blue_home=row.blue_home, red_home=row.red_home, patch=row.patch, blue_fp=blue_fp)

        blue_ratings.append(model.get_ratings(row.blue_team_id))
        red_ratings.append(model.get_ratings(row.red_team_id))
        blue_offsets.append(model.get_offset(row.blue_home))
        red_offsets.append(model.get_offset(row.red_home))
        bonus_hist.append(model.blue_bonus + model.get_patch_bonus(row.patch))
        fp_hist.append(model.fp_bonus)

    df['blue_win_prob'] = probs
    df['blue_rating'] = blue_ratings
    df['red_rating'] = red_ratings
    df['blue_offset'] = blue_offsets
    df['red_offset'] = red_offsets
    df['blue_bonus_after'] = bonus_hist
    df['fp_bonus_after'] = fp_hist
    return df, model


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

BURN_IN_END = pd.Timestamp('2025-01-01')    # 2024 = burn-in (not scored)
TRAIN_END = pd.Timestamp('2026-01-01')      # 2025 = train (choose settings here)
TEST_B_START = pd.Timestamp('2026-07-20')   # 2026 H1 = test_A, from here = test_B


def add_period(df):
    df = df.copy()
    conditions = [
        df['datetime_utc'] < BURN_IN_END,
        df['datetime_utc'] < TRAIN_END,
        df['datetime_utc'] < TEST_B_START,
    ]
    df['period'] = np.select(conditions, ['burn_in', 'train', 'test_A'], default='test_B')
    return df


def score_periods(df, model_name, settings="", y_prob='blue_win_prob', periods=('train', 'test_A', 'test_B')):
    """Brier and log loss per period, for all games and for cross-region events only."""
    df = add_period(df)
    run_date = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M")
    rows = []
    for p in periods:
        part = df[df['period'] == p]
        for subset, sub in [('all', part), ('intl', intl_only(part))]:
            rows.append({
                "model": model_name,
                "settings": settings,
                "period": p,
                "subset": subset,
                "brier_score": brier_score_loss(sub['blue_win'], sub[y_prob]),
                "log_loss_score": log_loss(sub['blue_win'], sub[y_prob], labels=[False, True]),
                "n_games": len(sub),
                "run_date": run_date,
            })
    return pd.DataFrame(rows)


def paired_bootstrap(df, prob_a, prob_b, n_boot=2000, periods=('test_A', 'test_B'), seed=0):
    """Is model B's log loss really lower than model A's on the same games?

    df: one row per game with blue_win, match_id, datetime_utc and the two probability columns.
    Resamples whole matches (games in a series aren't independent) n_boot times.
    Returns: diff = mean log loss B - A (negative = B better), its 95% interval, and p_b_better = share of
    resamples where B wins. Call a gain real when the interval stays below 0 (p_b_better >= 0.975).
    """
    d = add_period(df)
    d = d[d['period'].isin(periods)]
    y = d['blue_win'].to_numpy().astype(bool)

    def game_ll(p):
        p = np.clip(p.to_numpy(), 1e-15, 1 - 1e-15)
        return -np.where(y, np.log(p), np.log(1 - p))

    per_game = pd.DataFrame({'match_id': d['match_id'].to_numpy(), 'diff': game_ll(d[prob_b]) - game_ll(d[prob_a])})
    per_match = per_game.groupby('match_id')['diff'].agg(['sum', 'size'])
    sums, sizes = per_match['sum'].to_numpy(), per_match['size'].to_numpy()
    idx = np.random.default_rng(seed).integers(0, len(per_match), size=(n_boot, len(per_match)))
    boot = sums[idx].sum(axis=1) / sizes[idx].sum(axis=1)
    return {'A': prob_a, 'B': prob_b, 'diff': per_game['diff'].mean(),
            'ci_low': np.percentile(boot, 2.5), 'ci_high': np.percentile(boot, 97.5),
            'p_b_better': (boot < 0).mean(), 'n_games': len(per_game), 'n_matches': len(per_match)}


def pivot_scores(results, value='log_loss_score'):
    return results.pivot_table(index='model', columns=['period', 'subset'], values=value).round(4)


def save_results(results, path="results/model_comparison_periods.csv"):
    """Append the test rows (test_A, test_B) to the comparison CSV."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tests = results[results['period'].isin(['test_A', 'test_B'])]
    tests.to_csv(path, mode="a", index=False, header=not os.path.exists(path))


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------

def _team_history(elo_df):
    """One row per team per game: rating, home region and region offset after that game."""
    cols = ['datetime_utc', 'match_id', 'game_num']
    blue = elo_df[cols + ['blue_team_id', 'blue_rating', 'blue_home']].rename(
        columns={'blue_team_id': 'team_id', 'blue_rating': 'team_rating', 'blue_home': 'region'})
    red = elo_df[cols + ['red_team_id', 'red_rating', 'red_home']].rename(
        columns={'red_team_id': 'team_id', 'red_rating': 'team_rating', 'red_home': 'region'})
    return pd.concat([blue, red], ignore_index=True).sort_values(cols)


def _offsets_as_of(elo_df, cutoff):
    """Each region's offset after the last game before `cutoff` that involved it."""
    before = elo_df[elo_df['datetime_utc'] < cutoff]
    cols = ['datetime_utc', 'match_id', 'game_num']
    blue = before[cols + ['blue_home', 'blue_offset']].rename(columns={'blue_home': 'region', 'blue_offset': 'offset'})
    red = before[cols + ['red_home', 'red_offset']].rename(columns={'red_home': 'region', 'red_offset': 'offset'})
    both = pd.concat([blue, red], ignore_index=True).sort_values(cols)
    return both.groupby('region')['offset'].last()


def _pending_regression(top, cutoff, settings, base_rating=1500):
    """Apply the start-of-year regression to teams that haven't played yet in the cutoff's year.

    run_elo only regresses a team when it plays (continuity mode) or when the first game of a new year is
    processed, so without this an early-season ranking would show last year's ratings.
    Uses the continuity of the team's first game of that year when it's known (rosters are announced
    before the season), else regress_frac.
    """
    regress_frac = settings.get('regress_frac', 0)
    continuity = settings.get('continuity')
    rf_full, rf_new = settings.get('rf_full'), settings.get('rf_new')
    year = cutoff.year

    def regressed(team, rating, last_game):
        gap = year - last_game.year
        if gap <= 0:
            return rating
        dev = (rating - base_rating) * (1 - regress_frac) ** (gap - 1)
        frac = regress_frac
        if continuity is not None:
            cont = continuity.get((team, year), (np.nan,))[0]
            if pd.notna(cont):
                frac = rf_new + (rf_full - rf_new) * cont
        return base_rating + (1 - frac) * dev

    top = top.copy()
    top['team_rating'] = [regressed(t, r, lg) for t, r, lg in zip(top.index, top['team_rating'], top['last_game'])]
    return top


def ranking(elo_df, cutoff, active_days=None, team_names=None, settings=None):
    """Global ranking as of `cutoff`: team rating + its region's offset, both as of that date.

    active_days: keep only teams that played in the `active_days` before the cutoff.
    team_names: optional Series team_id -> short name for display.
    settings: the run_elo settings used for elo_df (e.g. STANDARD). If given, teams that haven't played
              yet in the cutoff's year get their pending start-of-year regression.
    """
    cutoff = pd.Timestamp(cutoff)
    hist = _team_history(elo_df)
    hist = hist[hist['datetime_utc'] < cutoff]
    last = hist.groupby('team_id').last()

    top = last[['team_rating', 'region', 'datetime_utc']].rename(columns={'datetime_utc': 'last_game'})
    if settings is not None:
        top = _pending_regression(top, cutoff, settings)
    top['offset'] = top['region'].map(_offsets_as_of(elo_df, cutoff)).fillna(0)
    top['effective'] = top['team_rating'] + top['offset']

    if active_days is not None:
        top = top[top['last_game'] >= cutoff - pd.Timedelta(days=active_days)]
    if team_names is not None:
        ids = top.index.to_series()
        top.insert(0, 'name', ids.map(team_names).fillna(ids))

    top = top.sort_values('effective', ascending=False).reset_index()
    top.index = top.index + 1
    return top


def weekly_rankings(elo_df, start, end, settings=None, active_days=180, team_names=None, freq='W-MON'):
    """One ranking per week (as of each Monday 00:00 UTC by default), stacked into one long table.

    Adds rank / rank_change / effective_change vs the previous week (NaN when the team wasn't ranked then).
    active_days defaults to 180 so the off-season (no games from Worlds to January) keeps its teams.
    """
    frames = []
    for cutoff in pd.date_range(start, end, freq=freq):
        r = ranking(elo_df, cutoff, active_days=active_days, team_names=team_names, settings=settings)
        frames.append(r.rename_axis('rank').reset_index().assign(week=cutoff))
    weekly = pd.concat(frames, ignore_index=True)

    weekly = weekly.sort_values(['team_id', 'week'])
    prev = weekly.groupby('team_id')[['rank', 'effective', 'week']].shift()
    consecutive = (weekly['week'] - prev['week']) == pd.Timedelta(weeks=1)
    weekly['rank_change'] = (prev['rank'] - weekly['rank']).where(consecutive)   # + = moved up
    weekly['effective_change'] = (weekly['effective'] - prev['effective']).where(consecutive)
    cols = ['week', 'rank', 'team_id'] + (['name'] if 'name' in weekly else []) + \
           ['region', 'effective', 'team_rating', 'offset', 'last_game', 'rank_change', 'effective_change']
    return weekly.sort_values(['week', 'rank'])[cols].reset_index(drop=True)


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------

def _ratings_asof(df, ratings, col):
    """Add blue_<col> / red_<col>: each team's value from the latest snapshot strictly before the game."""
    ratings = ratings.sort_values('date')
    out = df.sort_values('datetime_utc')
    for side in ['blue', 'red']:
        r = ratings[['date', 'team_id', col]].rename(columns={'team_id': f'{side}_team_id', col: f'{side}_{col}'})
        out = pd.merge_asof(out, r, left_on='datetime_utc', right_on='date', by=f'{side}_team_id',
                            direction='backward', allow_exact_matches=False).drop(columns='date')
    return out


def gpr_benchmark(elo_df, gpr, settings=None):
    """Compare our model with Riot's Global Power Rankings, game by game.

    Riot only publishes a snapshot about every 10 days, so besides our live predictions (blue_win_prob)
    this adds `ours_frozen`: our effective ratings frozen at the same snapshot dates, the fair comparison.
    Each frozen rating (ours_frozen, riot_elo, riot_gpr) becomes a win probability through a logistic fit
    on the train period only: P(blue) = 1 / (1 + exp(-(a + b * (blue - red) / 400))).
    Keeps only games where both teams have all three ratings. Returns (games, fits).
    """
    from sklearn.linear_model import LogisticRegression

    snaps = sorted(gpr['date'].unique())
    frozen = pd.concat([ranking(elo_df, d, settings=settings)[['team_id', 'effective']].assign(date=d)
                        for d in snaps], ignore_index=True)

    cols = ['game_id', 'match_id', 'datetime_utc', 'tournament_id', 'event_region', 'blue_team_id', 'red_team_id',
            'blue_win', 'blue_win_prob']
    df = elo_df[cols].copy()
    df = _ratings_asof(df, gpr, 'gpr_score')
    df = _ratings_asof(df, gpr, 'riot_elo')
    df = _ratings_asof(df, frozen, 'effective')
    sides = ['blue_gpr_score', 'red_gpr_score', 'blue_riot_elo', 'red_riot_elo', 'blue_effective', 'red_effective']
    df = add_period(df.dropna(subset=sides)).sort_values('datetime_utc')

    fits = {}
    for name, col in [('ours_frozen', 'effective'), ('riot_elo', 'riot_elo'), ('riot_gpr', 'gpr_score')]:
        x = ((df[f'blue_{col}'] - df[f'red_{col}']) / 400).to_frame('diff')
        train = df['period'] == 'train'
        lr = LogisticRegression(C=1e6).fit(x[train], df.loc[train, 'blue_win'])
        df[name] = lr.predict_proba(x)[:, 1]
        fits[name] = {'intercept': lr.intercept_[0], 'slope': lr.coef_[0][0]}
    return df, pd.DataFrame(fits).T

