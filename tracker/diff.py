"""
Computes client-level diffs between two monthly snapshots.

Identity is person-based (name_key = normalized first+last name), not
policy-based. This means plan switches and AEP rollovers are treated as
retention, not churn+new.
"""

import re
from typing import Optional

import pandas as pd


# Active statuses — used to prefer active rows when a person has multiple plans
_ACTIVE_STS = {"Effectuated", "PendingEffectuation", "PendingFollowups"}
_STATUS_RANK = {s: 1 for s in _ACTIVE_STS}   # active → rank 1 (sorts last = "last")


# A Dec-31 term date is the natural END OF A PLAN YEAR, not a cancellation.
# During OEP, CMS's Batch Auto Re-enrollment (BAR) issues the renewed policy a
# BRAND-NEW ffm_app_id that the agent cannot see until he search-&-claims it
# (HealthSherpa "Renewal pathways": "CMS creates a new FFM application ID...
# agents need to search & claim the new FFM ID... to view this in the dashboard",
# and passive renewals are invisible to agents until after Dec 15). So a
# passively-renewed client LOOKS like a vanished client: their old plan terms
# 12/31 and nothing replaces it in the export. Reporting that as a confirmed
# loss (or an AOR steal) would false-alarm across a whole book every January.
# Treat the shape as a ROLLOVER TO VERIFY instead. (Ethan 2026-09-01.)
_GENUINE_CANCEL_TEXT = re.compile(
    r"cancel|member|request|non[- ]?payment|nonpayment|termin|delinqu|failed|unpaid|expired"
    r"|aor|taken|another agent|switch",
    re.I)


def is_plan_year_rollover(row) -> bool:
    """True when a client's only 'loss' signal is a plan-year-end (Dec 31) term
    date with no real cancellation language — i.e. probably a passive renewal
    whose new FFM app id hasn't been claimed yet, not a lost client."""
    td = pd.to_datetime(row.get("term_date"), errors="coerce")
    if pd.isna(td) or (td.month, td.day) != (12, 31):
        return False
    note = " ".join(str(row.get(c) or "") for c in
                    ("cancel_notes", "cancel_reason", "loss_basis"))
    return not _GENUINE_CANCEL_TEXT.search(note)


def _person_key(df: pd.DataFrame, month_col: Optional[str] = None) -> pd.Series:
    """
    Stable person-level key.

    Normally: name_key (normalized first+last name).

    Name-collision fallback: if the same name appears as two or more ACTIVE rows
    within the same month snapshot (genuine different people with the same name),
    append ffm_subscriber_id to disambiguate: "john smith|0012345678".

    Plan switches are NOT collisions — a switcher produces one terminated row and one
    active row in the same month; only the active row survives dedup, so only one
    active row per name exists and the collision guard never fires.

    month_col: name of the column holding the month key in a multi-month DataFrame.
               When None the entire df is treated as one snapshot.
    """
    from tracker.ingest import match_client_id
    df = match_client_id(df)

    nk  = df.get("name_key",          pd.Series("", index=df.index)).fillna("").astype(str).str.strip()
    sid = df.get("ffm_subscriber_id", pd.Series("", index=df.index)).fillna("").astype(str).str.strip()
    ck  = df.get("client_key",        pd.Series("", index=df.index)).fillna("").astype(str)

    # Detect within-snapshot name collisions among active rows
    active_mask = df["status"].isin(_ACTIVE_STS) if "status" in df.columns else pd.Series(True, index=df.index)

    tmp = pd.DataFrame({"nk": nk, "sid": sid, "active": active_mask}, index=df.index)
    if month_col and month_col in df.columns:
        tmp["month"] = df[month_col]
        group_cols = ["month", "nk"]
    else:
        tmp["month"] = "_"
        group_cols = ["month", "nk"]

    # Names with ≥2 distinct non-empty sub_ids among active rows in the same snapshot
    active_tmp = tmp[tmp["active"] & (tmp["sid"] != "")]
    counts = active_tmp.groupby(group_cols)["sid"].nunique()
    collision_pairs = set(counts[counts > 1].index)   # set of (month, nk) tuples

    # Build key: collision rows get name|sub_id, everyone else gets name
    key = nk.copy()
    if collision_pairs:
        mo_series = tmp["month"]
        for idx in df.index:
            pair = (mo_series.at[idx], nk.at[idx])
            if pair in collision_pairs and sid.at[idx]:
                key.at[idx] = f"{nk.at[idx]}|{sid.at[idx]}"

    return key.where(key != "", ck)


def _dedup_month(df: pd.DataFrame) -> pd.DataFrame:
    """
    Within a single month's snapshot, reduce to one row per person.
    Prefers active-status rows; among ties takes latest effective_date.
    """
    from tracker.ingest import match_client_id, normalize_name
    df = match_client_id(df).copy()
    df["_pkey"] = _person_key(df)
    df["_srank"] = df["status"].map(_STATUS_RANK).fillna(0)
    df["effective_date"] = pd.to_datetime(df.get("effective_date"), errors="coerce")

    df = df.sort_values(["_pkey", "_srank", "effective_date"])
    deduped = df.groupby("_pkey", sort=False).last().reset_index()
    deduped = deduped.rename(columns={"_pkey": "name_key"})
    deduped = deduped.drop(columns=["_srank"], errors="ignore")
    return deduped


def compute_diff(df_a: pd.DataFrame, df_b: pd.DataFrame) -> dict:
    """
    Compare month A (older) to month B (newer) at the PERSON level.
    A plan switch (same name, different policy_id) counts as 'stayed', not lost+new.
    Returns dict with keys: new, missing, stayed.
    """
    a = _dedup_month(df_a).set_index("name_key")
    b = _dedup_month(df_b).set_index("name_key")

    keys_a = set(a.index)
    keys_b = set(b.index)

    new_keys     = keys_b - keys_a
    missing_keys = keys_a - keys_b
    stayed_keys  = keys_a & keys_b

    new_df     = b.loc[list(new_keys)].reset_index()
    missing_df = a.loc[list(missing_keys)].reset_index()
    stayed_df  = b.loc[list(stayed_keys)].reset_index()

    return {"new": new_df, "missing": missing_df, "stayed": stayed_df}


def build_all_clients(months: dict) -> pd.DataFrame:
    """
    Build a cumulative person-level roster across all months.

    One row per person (matched by name_key).
    - effective_date  = earliest plan start across all plans (true book entry date)
    - carrier/status/net_premium/applicant_count = most recent active plan, or
      most recent plan if no active plan exists
    - term_date       = NaT if the person has any currently active plan;
                        else max(term_date) across all their plans
    - months_on_book  = calendar months from effective_date to latest snapshot month
    """
    from tracker.ingest import match_client_id

    rows = []
    for month_key in sorted(months.keys()):
        df = match_client_id(months[month_key]).copy()
        df["month"] = month_key
        rows.append(df)

    if not rows:
        return pd.DataFrame()

    all_df = pd.concat(rows, ignore_index=True)

    # Ensure person key exists on every row (pass month_col so collision detection
    # is scoped per-month, not across all months — prevents plan switches from
    # being misidentified as name collisions)
    all_df["_pkey"] = _person_key(all_df, month_col="month")

    # Status rank: active rows sort last so "last" aggregation picks them
    all_df["_srank"] = all_df["status"].map(_STATUS_RANK).fillna(0)
    # Month this row was ACTIVE (blank otherwise) → the max per person is the last
    # month a snapshot showed them active. That's the anchor for dating a loss when
    # a client is gone but carries no cancel date (see assign_loss_months).
    all_df["_active_month"] = all_df["month"].where(all_df["_srank"] == 1, "")
    # Was this person ever seen in a HealthSherpa (FFM) export? If so they're an
    # FFM client and carrier-truth should reconcile them; if they only ever came
    # from a state-based-marketplace (access) export, carrier-truth must leave
    # them alone (they're legitimately absent from the FFM carrier-portal files).
    # Missing source (legacy snapshots) defaults to HS to preserve old behavior.
    all_df["_is_hs"] = (
        all_df["source"].astype(str).str.lower() != "access"
        if "source" in all_df.columns else True
    )
    all_df["effective_date"] = pd.to_datetime(all_df.get("effective_date"), errors="coerce")
    all_df["term_date"]      = pd.to_datetime(all_df.get("term_date"),      errors="coerce")
    all_df["submission_date"] = pd.to_datetime(all_df.get("submission_date"), errors="coerce")

    from tracker.config import get_agent as _get_agent
    _ag = _get_agent()
    _aor = (all_df["policy_aor"].fillna("").astype(str)
            if "policy_aor" in all_df.columns else pd.Series("", index=all_df.index))
    _aor_l = _aor.str.strip().str.lower()
    _foreign_aor = (~_aor_l.isin(["", "none", "nan"])
                    & ~_aor.str.contains(str(_ag["npn"]), regex=False)
                    & ~(_aor_l.str.contains(str(_ag["first_name"]).lower(), regex=False)
                        & _aor_l.str.contains(str(_ag["last_name"]).lower(), regex=False)))

    # NEXT YEAR'S APPLICATION NEVER REPLACES THIS YEAR'S PLAN (Ethan 2026-12-02).
    # HealthSherpa drops a client's current-year row from its export as soon as ANY
    # next-year application is started, so the newest snapshot holds only that next-year
    # app. Taking it as the person's record let a 2027 app the client cancelled before
    # it began ("Canceled at the member's request") stand in for a 2026 plan their
    # carrier book shows in force and paid through 12/31: the record took the 2027 app id
    # and status, was dated ~10/31 by the commission chain, and was counted lost (8
    # people on Dec 2). An app that starts in a later plan year says nothing about this
    # year's coverage, so its rows are SET ASIDE (left out of the person's record):
    #   1. every next-year row of a person who has a row for THIS plan year: the record
    #      is their last-seen this-year plan, and carrier-book truth rules its status
    #      downstream as for everyone (an expired verification on that plan, too);
    #   2. every next-year row of a person with no this-year row whose NEWEST next-year
    #      state is not active (cancelled, unsubmitted): not a loss this year. With
    #      nothing else left the person drops out, and a carrier book that has their plan
    #      adds them back (one 2026 client known only from the Ambetter book; the others
    #      never had a plan with him). All their next-year rows go, not just the cancelled
    #      one: an app pending in November and cancelled in December must not fall back
    #      to the stale November "pending" row and read as active.
    # The set-aside rows still count as seen (last_seen): the person IS in the newest
    # export, so the "missing from the latest export" tripwire stays quiet. The newest
    # one is carried as next_app_* for the upload text's "Signed" count. A this-year plan
    # that was active when HealthSherpa dropped it for the next-year app stays the
    # record over older this-year apps HealthSherpa still exports (a cancelled duplicate
    # app kept sitting in the export next to one client's real plan).
    # WHO the agent is still moves at once, both ways, so this never moves anyone between
    # "his" and "taken": a next-year app ANOTHER agent wrote still stands in (a client
    # switched to another agent is counted taken right away — his rule, Nov 14 2026), and
    # so does his own next-year app for a client whose this-year plan is another agent's
    # (a win-back counts when he writes it). From Jan 1 these are the current plan
    # year's apps and take over as usual.
    _plan_year = pd.Timestamp.today().year
    _yr = all_df["effective_date"].dt.year
    _next_yr = _yr > _plan_year
    _this_yr = _yr == _plan_year
    _has_this = all_df["_pkey"].map(_this_yr.groupby(all_df["_pkey"]).any()).eq(True)
    _aor_blank = _aor_l.isin(["", "none", "nan"])
    _this_aor = all_df[_this_yr & ~_aor_blank].assign(_fa=_foreign_aor)
    _this_taken = _this_aor.sort_values(["_pkey", "month", "_srank"]).groupby("_pkey")["_fa"].last()
    _cur_taken = all_df["_pkey"].map(_this_taken).eq(True)
    _ny_last = (all_df[_next_yr].sort_values(["_pkey", "month", "_srank"])
                .groupby("_pkey")["_srank"].last())         # newest next-year state (active last)
    _ny_dead = all_df["_pkey"].map(_ny_last).eq(0)
    _set_aside = _next_yr & ~_foreign_aor & (
        (_has_this & ~_cur_taken)                            # 1. this year's plan is the record
        | (~_has_this & _ny_dead))                           # 2. next-year app ended, no plan this year
    all_df["_sort_month"] = all_df["month"]
    _seen_all = all_df.groupby("_pkey")["month"].max()
    _next_app = pd.DataFrame()
    if _set_aside.any():
        _sa = all_df[_set_aside]
        _na = _sa.sort_values(["_pkey", "month", "_srank"]).groupby("_pkey").last()
        _next_app = pd.DataFrame({
            "next_app_id": _na["ffm_app_id"] if "ffm_app_id" in _na.columns else "",
            "next_app_status": _na["status"],
            "next_app_members": (_na["applicant_count"] if "applicant_count" in _na.columns
                                 else pd.Series(1, index=_na.index)),
        })
        # This year's active plan, last seen right before / while the next-year app
        # appeared, is treated as still in the export (sorts with the newest month).
        _ny_first = _sa.groupby("_pkey")["month"].min()
        _ny_last = _sa.groupby("_pkey")["month"].max()
        _kp = all_df[~_set_aside]
        _app = (_kp["ffm_app_id"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
                if "ffm_app_id" in _kp.columns else pd.Series("", index=_kp.index))
        _app_last = _kp.assign(_a=_app).groupby(["_pkey", "_a"])["month"].transform("max")
        _first = _kp["_pkey"].map(_ny_first)
        _prev = _first.map(lambda m: str(pd.Period(m, freq="M") - 1) if isinstance(m, str) else "")
        _carry = (_first.notna() & _this_yr[_kp.index] & (_kp["_srank"] == 1)
                  & (_kp["month"] == _app_last) & (_kp["month"] >= _prev)
                  & (_kp["month"] < _kp["_pkey"].map(_ny_last)))
        all_df.loc[_carry[_carry].index, "_sort_month"] = _kp["_pkey"].map(_ny_last)[_carry]
        all_df = all_df[~_set_aside].copy()
        _foreign_aor = _foreign_aor[~_set_aside]
        _aor_l = _aor_l[~_set_aside]

    # COVERAGE-END loss date (Ethan 2026-10-09). HealthSherpa's date_cancelled
    # (term_date) is the day HS PROCESSED a termination, not the day coverage
    # ended — its Oct 7-9 2026 re-sync stamped 10/08 on plans that ended in
    # April-Sept, and the commission-stop fallback dated some of those 2-3 months
    # late (Amber Lee: coverage ended 7/31, texted as a fresh loss on 10/09).
    # expiration_date (coverage_end) is the real last day in force. Trust it ONLY
    # where it means that, measured across every HS export Feb-Oct 2026:
    #   - Terminated rows only: active and Cancelled (never in force) rows carry
    #     the 12/31 plan-year default, which is not a coverage end;
    #   - the NEWEST snapshot only (older snapshots don't carry the column);
    #   - not in the future (a scheduled term isn't a loss yet);
    #   - not before the plan's start (ended before it began = never in force);
    #   - not a 12/31 plan-year end — that shape stays with the passive-renewal
    #     rollover guard (is_plan_year_rollover) and the existing dating chain;
    #   - from the person's NEWEST plan only: if that plan fails a test above, an
    #     older plan's mid-year end must not stand in for it (Matthew Pen: 2025
    #     Oscar app ended 8/18 next to a current SelectHealth plan);
    #   - not before a plan the snapshots already showed ACTIVE: the Oct re-sync
    #     swapped an older, terminated policy back into some export rows (Byron
    #     Domi: a 6/01 plan active Jun-Sep, the row now shows a Feb plan ended 4/30);
    #   - not on another agent's policy: a stolen client's row is the OTHER agent's
    #     plan, so its end isn't when Ethan lost them (the AOR steal date is).
    _cov_raw = (pd.to_datetime(all_df["coverage_end"], errors="coerce")
                if "coverage_end" in all_df.columns
                else pd.Series(pd.NaT, index=all_df.index, dtype="datetime64[ns]"))
    # "Newest" = the newest month that holds HealthSherpa rows: a GA/IL book staged
    # first in a new month must not switch coverage dating off.
    _hs_months = all_df.loc[all_df["_is_hs"].astype(bool), "month"]
    _hs_latest = _hs_months.max() if len(_hs_months) else max(months.keys())
    _in_latest = (all_df["month"] == _hs_latest) & all_df["_is_hs"].astype(bool)
    # Compare against the plan's real start day where ingest carried it (older
    # snapshots only have the month-rounded effective_date).
    _start = (pd.to_datetime(all_df["plan_start"], errors="coerce")
              if "plan_start" in all_df.columns
              else pd.Series(pd.NaT, index=all_df.index, dtype="datetime64[ns]")).fillna(all_df["effective_date"])
    _lm = all_df[_in_latest]
    _newest_idx = (_lm.assign(_ce=_cov_raw.loc[_lm.index],
                              _eff=_lm["effective_date"].fillna(pd.Timestamp.min))
                      .sort_values(["_pkey", "_eff", "_ce"], na_position="first")
                      .groupby("_pkey").tail(1).index)
    _max_active_eff = all_df["_pkey"].map(
        _start[all_df["_srank"] == 1].groupby(all_df.loc[all_df["_srank"] == 1, "_pkey"]).max())
    _cov_ok = (
        _in_latest
        & all_df.index.isin(_newest_idx)
        & (all_df["status"] == "Terminated")
        & ~_foreign_aor
        & _cov_raw.notna()
        & (_cov_raw <= pd.Timestamp.today().normalize())
        & ~((_cov_raw.dt.month == 12) & (_cov_raw.dt.day == 31))
        & (_start.isna() | (_cov_raw >= _start))
        & (_max_active_eff.isna() | (_cov_raw >= _max_active_eff))
    )
    all_df["_cov_end"] = _cov_raw.where(_cov_ok)

    # Sort: oldest month first, within same month inactive before active
    # → "last" in each group = most recent month, most active row
    # (_sort_month = month, except a this-year plan dropped for a next-year app, above)
    all_df = all_df.sort_values(["_pkey", "_sort_month", "_srank"])

    # Fields that come from the most-recent (last) row
    last_fields = {
        col: (col, "last")
        for col in [
            "client_name", "first_name", "last_name", "carrier",
            "state", "ffm_app_id", "ffm_subscriber_id", "net_premium", "applicant_count",
            "household_size", "subsidy",   # FPL floor + APTC context for the $0 Plan Review page
            "status", "client_key", "email", "phone", "cancel_notes",
            # HealthSherpa verification follow-ups — carry latest snapshot's values
            "dmi_outstanding", "dmi_expired", "svi_outstanding", "svi_expired", "followup_docs",
            # current agent of record (for AOR-taken detection on Re-Engage)
            "policy_aor", "last_ede_sync",
            # ownership signal — did Ethan ever enroll/submit this? (poaching changes
            # policy_aor but leaves npn_used intact, so "last" reliably preserves it).
            # Used to gate AOR-taken to clients he actually enrolled (Ethan 2026-08-15).
            "npn_used", "submitting_agent_name",
            # carrier-assigned policy ID (member's card) — most recent plan's
            "policy_number",
        ]
        if col in all_df.columns
    }

    agg = (
        all_df.groupby("_pkey")
        .agg(
            first_seen        = ("month",          "min"),
            last_seen         = ("month",          "max"),
            last_active       = ("_active_month",  "max"),  # last month seen ACTIVE
            effective_date    = ("effective_date", "min"),   # earliest plan start (tenure)
            current_effective = ("effective_date", "last"),  # most-recent active plan start (dispute/commission timing)
            submission_date   = ("submission_date", "min"),  # first time they signed with us
            _term_date_last   = ("term_date",      "last"),  # most recent term_date
            _has_active       = ("_srank",         "max"),   # 1 if any active plan exists
            _has_hs           = ("_is_hs",         "max"),   # seen in any HS export?
            # coverage end of the person's newest plan (NaT unless it passed every test)
            _cov_end          = ("_cov_end",       "max"),
            **last_fields,
        )
        .reset_index()
        .rename(columns={"_pkey": "name_key"})
    )
    # Set-aside next-year rows still count as seen; carry the newest one for the text.
    agg["last_seen"] = agg["name_key"].map(_seen_all).fillna(agg["last_seen"])
    for _c in ("next_app_id", "next_app_status", "next_app_members"):
        agg[_c] = agg["name_key"].map(_next_app[_c]) if _c in _next_app.columns else pd.NA

    # term_date: NaT when the person still has an active plan
    agg["term_date"] = agg["_term_date_last"].where(agg["_has_active"] == 0, other=pd.NaT)
    # A gone person whose newest HS row is Terminated with a trustworthy coverage
    # end is dated by THAT day — for ever-active clients (whose HS date was blanked
    # above) and never-active ones (whose date_cancelled may be a late re-sync
    # stamp) alike. loss_basis="coverage" marks it a CONFIRMED loss date, so the
    # upload text and the Re-Engage page treat it like a real carrier date, and
    # assign_loss_months leaves it alone (it never reaches the commission chain).
    agg["coverage_end"] = agg["_cov_end"]
    _use_cov = agg["status"].isin(["Cancelled", "Terminated"]) & agg["_cov_end"].notna()
    agg["term_date"] = agg["term_date"].where(~_use_cov, agg["_cov_end"])
    agg["loss_basis"] = ""
    agg.loc[_use_cov, "loss_basis"] = "coverage"
    # source: "healthsherpa" if seen in any FFM export, else "access" (exchange-only)
    agg["source"] = agg["_has_hs"].map(lambda x: "healthsherpa" if x else "access")
    agg = agg.drop(columns=["_term_date_last", "_has_active", "_has_hs", "_cov_end"])

    # months_on_book: calendar months from effective_date to the latest snapshot month
    latest       = max(months.keys())
    latest_y     = int(latest[:4])
    latest_m     = int(latest[5:7])

    def _calendar_months(eff_date) -> Optional[int]:
        try:
            eff = pd.Timestamp(eff_date)
            if pd.isna(eff):
                return None
            # completed months (matches report.py's day-aware tenure)
            return max((latest_y - eff.year) * 12 + (latest_m - eff.month), 0)
        except Exception:
            return None

    agg["months_on_book"] = agg["effective_date"].apply(_calendar_months)

    # ── HS-terminal FLAG (Ethan 2026-08-26) ─────────────────────────────────
    # Mark policies the NEWEST HealthSherpa snapshot shows as terminal (Cancelled/
    # Terminated), keyed by ffm_app_id. This does NOT change `status` — carrier-truth
    # still governs the global active book (a policy HS shows cancelled can be carrier-
    # confirmed active). The $0 Plan Review page uses this flag to hide clients that
    # HealthSherpa itself shows cancelled. (Amber Myrick & ~10 others.)
    agg["hs_terminal"] = False
    if "ffm_app_id" in agg.columns and len(months):
        import re as _re
        _latest  = max(months.keys())
        _hs_term = all_df[(all_df["month"] == _latest)
                          & (all_df["_is_hs"] == True)
                          & (all_df["status"].isin(["Cancelled", "Terminated"]))]
        if len(_hs_term):
            def _nid(v):
                v = _re.sub(r"\.0$", "", str(v or "").strip())
                return v if v and v.lower() != "nan" else ""
            _term_ids = {_nid(_r.get("ffm_app_id")) for _, _r in _hs_term.iterrows()}
            _term_ids.discard("")
            if _term_ids:
                agg["hs_terminal"] = agg["ffm_app_id"].map(_nid).isin(_term_ids)

    cols = [
        "name_key", "client_key", "first_name", "last_name", "carrier",
        "effective_date", "current_effective", "term_date", "status", "state", "ffm_app_id", "ffm_subscriber_id",
        "email", "phone", "cancel_notes", "net_premium", "applicant_count", "household_size", "subsidy", "first_seen", "last_seen", "last_active", "months_on_book",
        "dmi_outstanding", "dmi_expired", "svi_outstanding", "svi_expired", "followup_docs",
        "policy_aor", "last_ede_sync", "policy_number", "submission_date", "source",
        "npn_used", "submitting_agent_name", "hs_terminal", "coverage_end", "loss_basis",
        "next_app_id", "next_app_status", "next_app_members",
    ]
    return agg[[c for c in cols if c in agg.columns]]


def assign_loss_months(all_clients: pd.DataFrame, last_paid=None, ledger_path=None) -> pd.DataFrame:
    """Give every gone client a real loss date so churn/loss math counts them.

    A client marked Cancelled/Terminated (AOR-taken, verification-expired, or a
    HealthSherpa cancellation with no date) often has NO term_date. The MoM engine
    dates losses by term_date, so a dateless gone client was counted ACTIVE forever
    and never registered as a loss — understating churn and overstating LTV.

    For each gone client with no real carrier cancel date, find the month his
    commission stopped (money doesn't lie), matched to the commission records in
    this priority:
      1. by POLICY ID (exact) — name-independent, so misspelled / nickname / maiden
         names still match;
      2. by name_key (first+last letters, exact);
      3. by FUZZY name within the SAME carrier brand — a close name that also shares
         the carrier (corroborated so we don't link two different people).
    If no commission match: exchange sync (last_ede_sync), then the last month a
    snapshot showed them active. Never dated later than the current month. Plan
    switches (retention) are skipped. Dated losses are flagged term_estimated=False.

    `last_paid` = {"by_policy": {policy: 'YYYY-MM'}, "by_name": {name_key: 'YYYY-MM'},
    "by_carrier_names": {brand: {name_key: 'YYYY-MM'}}}. A flat {name_key: month} dict
    is also accepted (used as by_name only).

    Must run AFTER all status rules (carrier-truth, AOR, verification, plan-switch).
    """
    if all_clients is None or all_clients.empty or "status" not in all_clients.columns:
        return all_clients
    import re, difflib
    df = all_clients
    lp = last_paid if isinstance(last_paid, dict) else {}
    if "by_policy" in lp or "by_name" in lp or "by_carrier_names" in lp:
        by_policy = lp.get("by_policy", {}) or {}
        by_name   = lp.get("by_name", {}) or {}
        by_carrier = lp.get("by_carrier_names", {}) or {}
    else:
        by_policy, by_name, by_carrier = {}, dict(lp), {}
    churned = {"Cancelled", "Terminated"}
    if "term_estimated" not in df.columns:
        df["term_estimated"] = False
    if "term_date" not in df.columns:
        df["term_date"] = pd.NaT
    # loss_basis records HOW a gone client's loss date was derived so downstream
    # can tell a CONFIRMED loss month (real carrier date, or commission-stop =
    # money actually stopped) from an INFERRED one (exchange-sync / last-active
    # proxy). Left "" for real-dated losses (they never pass through _freeze).
    if "loss_basis" not in df.columns:
        df["loss_basis"] = ""
    # Rows appended after build_all_clients (carrier-portal adds, manual adds) carry
    # NaN; keep the invariant that every row has a string basis.
    df["loss_basis"] = df["loss_basis"].fillna("").astype(str)

    # Loss-date freeze ledger (data/loss_dates.json): remembers each gone client's
    # stamped loss month so drifting inputs can't keep re-dating the same loss.
    # See _freeze() and the UNFREEZE prune below. (Ethan 2026-07-24)
    from pathlib import Path as _Path
    import json as _json
    _lp = (_Path(ledger_path) if ledger_path is not None
           else _Path(__file__).resolve().parent.parent / "data" / "loss_dates.json")
    try:
        ledger = _json.loads(_lp.read_text()) if _lp.exists() else {}
    except Exception:
        ledger = {}

    def _as_bool(v) -> bool:
        return v if isinstance(v, bool) else str(v).strip().lower() in ("true", "1", "yes", "t")

    def _pk(f, l) -> str:
        return re.sub(r"[^a-z]", "", f"{f}{l}".lower())

    def _polnorm(x) -> str:
        return re.sub(r"[^0-9a-z]", "", str(x).lower())

    def _brand(c) -> str:
        c = str(c).lower()
        for kw, b in (("ambetter", "ambetter"), ("oscar", "oscar"), ("wellpoint", "anthem"),
                      ("anthem", "anthem"), ("unitedhealth", "uhc"), ("united health", "uhc"),
                      ("uhc", "uhc"), ("cigna", "cigna"), ("molina", "molina"),
                      ("selecthealth", "selecthealth"), ("select health", "selecthealth"),
                      ("blue", "bcbs"), ("bcbs", "bcbs")):
            if kw in c:
                return b
        return re.sub(r"[^a-z]", "", c)[:10] or "other"

    def _valid(m) -> bool:
        return isinstance(m, str) and len(m) >= 7 and m[:4].isdigit() and m[4] == "-"

    term   = pd.to_datetime(df.get("term_date"), errors="coerce")
    est    = df["term_estimated"].apply(_as_bool)
    reason = df.get("cancel_reason", pd.Series("", index=df.index)).fillna("").astype(str).str.lower()
    sync   = pd.to_datetime(df.get("last_ede_sync"), format="%m/%d/%Y %H:%M:%S", errors="coerce")
    sync   = sync.fillna(pd.to_datetime(df.get("last_ede_sync"), errors="coerce"))
    fn = df.get("first_name", pd.Series("", index=df.index)).fillna("").astype(str)
    ln = df.get("last_name",  pd.Series("", index=df.index)).fillna("").astype(str)
    pol = df.get("policy_number", pd.Series("", index=df.index)).fillna("").astype(str)
    carr = df.get("carrier", pd.Series("", index=df.index)).fillna("").astype(str)
    la = df.get("last_active", pd.Series(pd.NA, index=df.index)).astype(str)
    fs = df.get("first_seen",  pd.Series(pd.NA, index=df.index)).astype(str)
    cur = pd.Timestamp.today().to_period("M")

    gone      = df["status"].isin(churned)
    is_switch = reason.str.contains("switch")          # plan switch = retention, skip

    # COVERAGE-END PINS. build_all_clients dates a Terminated client by its HS
    # coverage-end day (loss_basis="coverage"); below, each such day is pinned in the
    # ledger. Re-apply a pin to a gone row that THIS run could not date by coverage
    # end (its HS row dropped out or stopped carrying it), so it keeps that day
    # instead of falling back to a later commission/sync month or a late
    # date_cancelled re-sync stamp — but only when the pin belongs to the CURRENT
    # plan episode (not before the latest plan's start; an older pin is dropped) and
    # is earlier than the date the row has now. Hand-verified (manual-lost) dates and
    # AOR steals keep their own dates.
    _cur_eff = (pd.to_datetime(df["current_effective"], errors="coerce")
                if "current_effective" in df.columns else pd.Series(pd.NaT, index=df.index))
    _own_date = reason.str.contains("verified terminated") | reason.str.startswith("aor taken")
    n_cov_pinned = 0
    for idx in df.index[gone & ~is_switch & (df["loss_basis"] != "coverage")]:
        _k = _pk(fn.at[idx], ln.at[idx])
        _prev = ledger.get(_k) if _k else None
        if not _prev or _prev.get("basis") != "coverage":
            continue
        _d = pd.to_datetime(_prev.get("date"), errors="coerce")
        if pd.isna(_d) or (pd.notna(_cur_eff.at[idx]) and _d < _cur_eff.at[idx]):
            ledger.pop(_k, None)               # unreadable, or pin from an earlier plan episode
            continue
        if _own_date.at[idx]:
            continue                           # manual-lost / AOR steal: its own date wins
        if pd.isna(term.at[idx]) or est.at[idx] or _d < term.at[idx]:
            df.at[idx, "term_date"] = _d
            df.at[idx, "term_estimated"] = False
            df.at[idx, "loss_basis"] = "coverage"
            n_cov_pinned += 1
    if n_cov_pinned:
        term = pd.to_datetime(df.get("term_date"), errors="coerce")
        est  = df["term_estimated"].apply(_as_bool)

    has_real  = gone & term.notna() & ~est             # real carrier cancel date — keep
    need      = gone & ~has_real & ~is_switch          # these need a loss date

    def _clamp(mstr):
        p = pd.Period(mstr[:7], freq="M")
        return p if p <= cur else cur

    # FREEZE: stamp a gone client's loss month ONCE and keep it, so drifting inputs
    # (last_ede_sync advances on every re-sync; last-active shifts as snapshots
    # grow) can't keep re-dating the same loss to "recently lost." A higher-
    # authority basis may UPGRADE it (money/commission-stop beats an exchange-sync
    # estimate); an equal-authority date may only move EARLIER, never later.
    _AUTH = {"commission": 3, "sync": 2, "active": 1}

    def _freeze(idx, mstr, basis):
        key = _pk(fn.at[idx], ln.at[idx])
        cand, auth = mstr[:7], _AUTH[basis]
        prev = ledger.get(key) if key else None
        if prev and prev.get("basis") == "coverage":
            prev = None    # a coverage pin is applied (or deliberately not) above; never as a month
        if prev:
            pa, pdt, pb = int(prev.get("auth", 0)), str(prev.get("date", ""))[:7], str(prev.get("basis", ""))
            if auth > pa:
                pass                                   # upgrade to the better source
            elif auth == pa and pdt:
                cand = min(cand, pdt)                  # never let it drift later
            else:
                cand, auth, basis = pdt, pa, (pb or basis)  # keep the frozen higher-authority record (date, auth AND basis)
        if key:
            ledger[key] = {"date": cand, "auth": auth, "basis": basis}
        df.at[idx, "term_date"] = _clamp(cand).to_timestamp("M")
        df.at[idx, "term_estimated"] = False
        # Stamp the WINNING basis (after ledger reconciliation) on the row.
        # A commission-stop or real carrier date is a confirmed recent loss; a
        # sync/active date only marks when we NOTICED the drop (last_ede_sync
        # advances to ~now on every re-sync), so it must not read as fresh.
        df.at[idx, "loss_basis"] = basis

    # COVERAGE-END dates (loss_basis="coverage") are confirmed loss DAYS. Pin each
    # one in the ledger at the top authority with the full date (re-applied above
    # if the HS row later stops carrying it). A "coverage" basis left on a row that
    # is no longer gone (won back / re-activated after build_all_clients) is cleared.
    _basis  = df["loss_basis"].fillna("").astype(str)
    has_cov = gone & (_basis == "coverage") & term.notna()
    df.loc[~gone & (_basis == "coverage"), "loss_basis"] = ""
    for idx in df.index[has_cov]:
        key = _pk(fn.at[idx], ln.at[idx])
        if key:
            ledger[key] = {"date": term.at[idx].strftime("%Y-%m-%d"), "auth": 4, "basis": "coverage"}

    src = {"policy": 0, "name": 0, "fuzzy": 0, "sync": 0, "active": 0, "none": 0}
    for idx in df.index[need]:
        nk = _pk(fn.at[idx], ln.at[idx])
        pn = _polnorm(pol.at[idx])
        mm = by_policy.get(pn) if len(pn) >= 5 else None
        if _valid(mm): _freeze(idx, mm, "commission"); src["policy"] += 1; continue
        mm = by_name.get(nk)
        if _valid(mm): _freeze(idx, mm, "commission"); src["name"] += 1; continue
        pool = by_carrier.get(_brand(carr.at[idx]), {})
        if pool and len(nk) >= 4:
            best_m, best_r = None, 0.0
            for cand_nk, cand_m in pool.items():
                r = difflib.SequenceMatcher(None, nk, cand_nk).ratio()
                if r > best_r:
                    best_r, best_m = r, cand_m
            if best_r >= 0.88 and _valid(best_m): _freeze(idx, best_m, "commission"); src["fuzzy"] += 1; continue
        if pd.notna(sync.at[idx]):
            _freeze(idx, sync.at[idx].strftime("%Y-%m"), "sync"); src["sync"] += 1; continue
        anchor = la.at[idx] if _valid(la.at[idx]) else fs.at[idx]
        if _valid(anchor): _freeze(idx, anchor, "active"); src["active"] += 1; continue
        src["none"] += 1

    # UNFREEZE (#5): a client who is no longer a dateless loss — won back / active
    # again, or now carrying a real carrier cancel date that supersedes the
    # estimate — is dropped from the ledger, so if they lapse again later they get
    # a fresh date instead of the stale frozen one.
    _still = {_pk(fn.at[idx], ln.at[idx]) for idx in df.index[need | has_cov]}
    for _k in [k for k in ledger if k not in _still]:
        del ledger[_k]
    try:
        _lp.parent.mkdir(parents=True, exist_ok=True)
        _lp.write_text(_json.dumps(ledger, indent=1, sort_keys=True))
    except Exception:
        pass

    if sum(src.values()):
        print(f"  Loss dating: dated {sum(src.values())} dateless gone client(s) — "
              f"policy-id {src['policy']}, name {src['name']}, fuzzy {src['fuzzy']}, "
              f"exchange-sync {src['sync']}, last-active {src['active']}, no-date {src['none']} "
              f"(frozen; {len(ledger)} in ledger)")
    if has_cov.any():
        print(f"  Loss dating: {int(has_cov.sum())} terminated client(s) dated by their HealthSherpa "
              f"coverage-end day" + (f" ({n_cov_pinned} from the pinned ledger — HS row no longer "
                                      f"carries it)" if n_cov_pinned else ""))
    return df


def build_history_pivot(months: dict) -> pd.DataFrame:
    """
    Month-by-month commission pivot: rows = clients, columns = months.
    """
    from tracker.ingest import match_client_id

    frames = []
    for month_key in sorted(months.keys()):
        df = match_client_id(months[month_key])[["client_key", "client_name", "commission"]].copy()
        df["month"] = month_key
        frames.append(df)

    if not frames:
        return pd.DataFrame()

    combined = pd.concat(frames, ignore_index=True)
    pivot = combined.pivot_table(
        index=["client_key", "client_name"],
        columns="month",
        values="commission",
        aggfunc="sum",
        fill_value=0,
    ).reset_index()
    pivot.columns.name = None
    return pivot
