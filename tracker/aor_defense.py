"""
AOR Defense — turn HealthSherpa's "AOR at risk" list into a workable call list.

Data sources (all local, PII-safe — data/ is gitignored):
  data/aor_at_risk.json   scraped from HealthSherpa's Clients → "AOR at risk" tab
                          [{name, exchange_id, type: changed|disconnected|both, last_synced}]
  data/aor_handled.json   {exchange_id: {outcome, date}} — what Ethan has dealt with
  input/healthsherpa.csv  the latest full client export (phone, carrier, premium, status)

Two very different situations on that list (Ethan's rule, 2026-07-01):
  "AOR was changed"          → another agent actually took the client. Fight/win back.
  "Marketplace disconnected" → usually STILL his client; he just clicks Reconnect to
                               confirm. Never treat these as lost.
The cloud app can't read local files, so run_report writes this table to the
"AOR Defense" sheet tab and the app falls back to reading that.
"""
import json
import re
from pathlib import Path

import pandas as pd

from tracker.diff import is_plan_year_rollover

_ROOT = Path(__file__).resolve().parent.parent
_RISK_PATH = _ROOT / "data" / "aor_at_risk.json"
_HANDLED_PATH = _ROOT / "data" / "aor_handled.json"
_BASELINE_PATH = _ROOT / "data" / "known_aor_risk.json"
_FIRST_SEEN_PATH = _ROOT / "data" / "aor_first_seen.json"
_HS_PATH = _ROOT / "input" / "healthsherpa.csv"

# Blended per-member commission (net ÷ member-months across carriers ≈ $22-23).
_PMPM = 23.0
_ACTIVE_ST = ("Effectuated", "PendingEffectuation", "PendingFollowups")

from tracker.config import get_agent
_AGENT = get_agent()
_ETHAN_NPN = _AGENT["npn"]


def _row_pks(rows) -> set:
    """The upload text's person keys for export rows: "<name key>@<state>#e:<email>" and
    "...#p:<phone>" (report._person_keys), to tell one client from a same-name stranger."""
    from tracker.auth_flips import _key as _nkey
    from tracker.state_roster import phone10
    out = set()
    for _, r in rows.iterrows():
        k = _nkey(r.get("first_name", ""), r.get("last_name", ""))
        if not k:
            continue
        ns = f"{k}@{str(r.get('state', '') or '').strip().lower()}"
        em = str(r.get("email", "") or "").strip().lower()
        ph = phone10(r.get("phone"))
        if "@" in em:
            out.add(f"{ns}#e:{em}")
        if ph:
            out.add(f"{ns}#p:{ph}")
    return out


def _load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def build_aor_defense(risk_path=_RISK_PATH, hs_path=_HS_PATH, handled_path=_HANDLED_PATH,
                      appointments=None):
    """Merge the scraped at-risk list with the HealthSherpa export into the
    defense table. Returns None if the scraped list isn't available.
    appointments: {STATE: [carrier keywords]} — when given, rows in a non-appointed
    state/carrier are dropped so the page matches Ethan's rule (only counts if it's a
    state AND carrier he works). (Ethan 2026-08-17.)"""
    risk = _load_json(risk_path, None)
    if not risk:
        return None

    hs = pd.DataFrame()
    if Path(hs_path).exists():
        hs = pd.read_csv(hs_path, dtype=str, low_memory=False).fillna("")
        hs["_xid"] = hs["ffm_app_id"].str.strip()
        hs = hs.drop_duplicates("_xid", keep="first").set_index("_xid")

    handled = _load_json(handled_path, {})

    # SECOND DETECTOR: data/known_aor.json — the "active but credited to another
    # agent" set the report maintains from the FULLY-PROCESSED book (carrier
    # truth applied). It catches steals HealthSherpa's at-risk tab hasn't listed
    # yet, and clients whose policies vanished from the current export once the
    # steal completed (Tammy, Maurice). Union in anyone the scrape didn't have.
    def _fl_key(name):
        # first + last token only, so "Christopher Cody Lokey" == "Christopher Lokey"
        p = str(name).split()
        return re.sub(r"[^a-z]", "", (p[0] + p[-1]).lower()) if p else ""
    scraped_names = {_fl_key(r.get("name", "")) for r in risk}
    known_aor = _load_json(_ROOT / "data" / "known_aor.json", {})
    known_pks = _load_json(_ROOT / "data" / "known_aor_pks.json", {})
    if not isinstance(known_pks, dict):
        known_pks = {}
    for k, disp in known_aor.items():
        if _fl_key(disp) in scraped_names:
            continue
        entry = {"name": disp, "exchange_id": "", "type": "changed", "last_synced": ""}
        if len(hs):
            parts = str(disp).split()
            fn, ln = (parts[0], parts[-1]) if len(parts) >= 2 else (str(disp), "")
            m = hs[(hs["first_name"].str.lower() == fn.lower())
                   & (hs["last_name"].str.lower().str.replace(r"[^a-z]", "", regex=True)
                      == re.sub(r"[^a-z]", "", ln.lower()))]
            if len(m):
                a = m["policy_aor"].fillna("").astype(str)
                foreign = m[a.str.strip().ne("") & ~a.str.contains("None")
                            & ~a.str.contains(_ETHAN_NPN) & ~a.str.contains(_AGENT["last_name"], case=False)]
                # WON BACK since that file was written (Ethan 2026-11-30). known_aor.json is
                # the PREVIOUS run's taken set (the upload text rewrites it after this runs).
                # No foreign AOR left and an active plan credited to him = the upload text's
                # own "won back" test, so don't list them as taken: Tomeika Mack, Brandy
                # Vedros, Koda Mckeever and Norman Collins were texted "newly taken" Nov 24-25
                # in the same runs that announced them won back (their new 2027 apps).
                _al = a.str.lower()
                _his_act = m[(a.str.contains(_ETHAN_NPN, regex=False)
                              | (_al.str.contains(_AGENT["first_name"].lower(), regex=False)
                                 & _al.str.contains(_AGENT["last_name"].lower(), regex=False)))
                             & m["policy_status"].isin(_ACTIVE_ST)]
                # Only when that active plan is the SAME person who was taken: their
                # name + state + email/phone key is among the keys the upload text saved
                # for this taken name (data/known_aor_pks.json). An active same-name client
                # elsewhere must not hide a steal whose own rows already left the export
                # (the case this detector is for); with no saved keys, nothing is skipped.
                if not len(foreign) and len(_his_act):
                    if _row_pks(_his_act) & set(known_pks.get(k) or []):
                        continue
                    # Not provably them: keep listing the steal, but never on an app that is
                    # active and his (that is someone else's plan, or a renewal of theirs).
                    _rest = m.drop(index=_his_act.index)
                    row = _rest.iloc[-1] if len(_rest) else None
                else:
                    row = (foreign.iloc[0] if len(foreign) else m.iloc[-1])
                if row is None:
                    risk.append(entry)
                    continue
                entry.update({
                    "exchange_id": str(row.get("ffm_app_id", "")).strip(),
                    "last_synced": str(row.get("last_ede_sync", ""))[:10],
                    "taken_by": (re.sub(r"\s*\(NPN.*\)", "", str(row.get("policy_aor", ""))).strip().title()
                                 if len(foreign) else ""),
                    "carrier": str(row.get("issuer", ""))[:34],
                    "state": str(row.get("state", "")),
                    "members": (lambda _n: 1 if pd.isna(_n) else max(int(_n), 1))(pd.to_numeric(row.get("applicant_count"), errors="coerce")),
                })
        risk.append(entry)

    # THIRD DETECTOR: the export's policy_aor is the GROUND TRUTH for who the
    # agent of record is right now. Scan the WHOLE export — anyone whose
    # policy_aor names another agent HAS been taken, regardless of policy status
    # or whether the at-risk scrape / known_aor listed them. This makes AOR
    # Defense the single complete, authoritative "taken" list, so it and
    # Re-Engage finally agree (Ethan 2026-07-13: "the most accurate data
    # possible of what's actually happening with my clients").
    # No reliable steal-DATE exists for clients the scrape never caught, so we
    # leave last_synced blank (shown as "unknown", sunk to the bottom) rather
    # than faking a recent date off the last data refresh.
    # Only clients who were EVER mine (I enrolled it — my NPN in npn_used — or I
    # submitted it) count as "taken". Without this, the ~230 clients who merely
    # appear in the HealthSherpa account under another agent (never mine) would
    # all be mis-counted as steals (they're already dropped by the report's
    # ownership filter; mirror that exact rule here).
    _fn_low, _ln_low = _AGENT["first_name"].lower(), _AGENT["last_name"].lower()
    def _ever_mine(row) -> bool:
        if _ETHAN_NPN in str(row.get("npn_used", "") or ""):
            return True
        sub = str(row.get("submitting_agent_name", "") or "").lower()
        return _fn_low in sub and _ln_low in sub

    # Never-held guard (Ethan 2026-08-25, corrected): a foreign policy_aor is only a real steal
    # if the AOR was EVER his. Mirror report.py: scan ALL snapshots for rows whose policy_aor
    # named HIM; a client never in that set was never his (claim or no claim) and must not be
    # listed as taken (John/Cynthia). A client whose AOR was his in some snapshot IS a real
    # steal (Laikka Batiste) and stays on the list.
    import glob as _glob_bn
    def _aor_is_his_ad(a):
        al = str(a or "").lower()
        return (_ETHAN_NPN in str(a)) or (_AGENT["last_name"].lower() in al and _AGENT["first_name"].lower() in al)
    _his_ids, _his_names = set(), set()
    for _sp in sorted(_glob_bn.glob(str(_ROOT / "snapshots" / "*healthsherpa*.parquet"))):
        try:
            _pdf = pd.read_parquet(_sp)
        except Exception:
            continue
        _plc = {c.lower(): c for c in _pdf.columns}
        if "policy_aor" not in _plc:
            continue
        _hu = _pdf[_plc["policy_aor"]].apply(_aor_is_his_ad)
        if "ffm_app_id" in _plc:
            for _v in _pdf.loc[_hu, _plc["ffm_app_id"]].astype(str):
                _v = re.sub(r"\.0$", "", _v.strip())
                if _v and _v.lower() != "nan":
                    _his_ids.add(_v)
        if "first_name" in _plc and "last_name" in _plc:
            _his_names.update(zip(
                _pdf.loc[_hu, _plc["first_name"]].astype(str).str.strip().str.lower(),
                _pdf.loc[_hu, _plc["last_name"]].astype(str).str.strip().str.lower()))
    _have_his = bool(_his_ids or _his_names)

    def _never_held(row) -> bool:
        if not _have_his:
            return False                      # scan failed → don't suppress any steal
        _pid = re.sub(r"\.0$", "", str(row.get("ffm_app_id", "") or "").strip())
        if _pid and _pid.lower() != "nan" and _pid in _his_ids:
            return False
        return (str(row.get("first_name", "")).strip().lower(),
                str(row.get("last_name", "")).strip().lower()) not in _his_names

    existing_keys = {_fl_key(r.get("name", "")) for r in risk}
    if len(hs) and "policy_aor" in hs.columns:
        for _, row in hs.reset_index().iterrows():
            aor = str(row.get("policy_aor", "") or "")
            a_low = aor.lower()
            is_foreign = (aor.strip() != "" and "none" not in a_low and "nan" not in a_low
                          and _ETHAN_NPN not in aor
                          and _AGENT["last_name"].lower() not in a_low
                          and _AGENT["first_name"].lower() not in a_low)
            if not is_foreign or not _ever_mine(row) or _never_held(row):
                continue
            disp = f"{row.get('first_name','')} {row.get('last_name','')}".strip()
            if not disp or _fl_key(disp) in existing_keys:
                continue
            existing_keys.add(_fl_key(disp))
            _mn = pd.to_numeric(row.get("applicant_count"), errors="coerce")
            risk.append({
                "name": disp,
                "exchange_id": str(row.get("ffm_app_id", "")).strip(),
                "type": "changed",
                "last_synced": "",  # honest: no scrape date for these
                "taken_by": re.sub(r"\s*\(NPN.*\)", "", aor).strip().title(),
                "carrier": str(row.get("issuer", ""))[:34],
                "state": str(row.get("state", "")),
                "members": 1 if pd.isna(_mn) else max(int(_mn), 1),
            })

    # First-detection freeze: remember the earliest date we ever saw each steal
    # so an old steal can't keep re-dating itself to "fresh" on every re-sync.
    first_seen = _load_json(_FIRST_SEEN_PATH, {})
    _today = pd.Timestamp.today().normalize()
    # Carrier normalization for the appointed gate: map the FULL issuer to its canonical
    # brand (AMGP GA→Anthem/Wellpoint, Simply FL→Wellpoint) — same alias table the ingest
    # uses — so a real loss hiding under a carrier's legal name isn't wrongly dropped.
    _ALIASES, _norm_car = {}, None
    if appointments:
        try:
            import yaml as _yaml
            from tracker.ingest import _normalize_carrier as _norm_car
            _ALIASES = _yaml.safe_load((_ROOT / "config" / "carrier_configs.yaml").read_text()).get("carrier_aliases", {})
        except Exception:
            _norm_car = None
    rows = []
    for r in risk:
        xid = str(r.get("exchange_id", "")).strip()
        typ = r.get("type", "")
        kind = "Taken" if typ in ("changed", "both") else "Disconnected"
        m = hs.loc[xid] if (len(hs) and xid in hs.index) else None

        # Snapshot-sourced entries carry their own details (the client may be
        # gone from today's export); the export row overrides when present.
        taken_by = r.get("taken_by", "")
        carrier = r.get("carrier", "")
        state = r.get("state", "")
        members = int(r.get("members", 1) or 1)
        phone = status = ""
        _ncar = "__UNKNOWN__"   # snapshot-sourced rows have no full issuer → don't risk hiding a steal
        if m is not None:
            aor = str(m.get("policy_aor", ""))
            if aor.strip() and _ETHAN_NPN not in aor and _AGENT["last_name"].lower() not in aor.lower():
                taken_by = re.sub(r"\s*\(NPN.*\)", "", aor).strip().title()
            _full_iss = str(m.get("issuer", ""))
            carrier = _full_iss[:34]
            # normalized brand if an alias matches, else the raw full issuer — same value
            # the report's appointment filter matches against (e.g. SelectHealth, Molina
            # have no alias but ARE appointed under their raw name).
            _ncar = (_norm_car(_full_iss, _ALIASES) or _full_iss) if _norm_car else "__UNKNOWN__"
            state = str(m.get("state", ""))
            phone = str(m.get("phone", ""))
            status = str(m.get("policy_status", ""))
            _mn = pd.to_numeric(m.get("applicant_count"), errors="coerce")
            members = 1 if pd.isna(_mn) else max(int(_mn), 1)

        h = handled.get(xid, {})
        # "Taken On" = the FIRST date we ever detected this steal, FROZEN in
        # data/aor_first_seen.json. HealthSherpa's last_ede_sync advances every
        # time it re-syncs a client, so reading it raw made an old steal look
        # freshly taken on every refresh and re-sort to the top. Seed from the
        # earliest last_ede_sync we've seen (the tightest upper bound on the real
        # switch — HealthSherpa syncs on a lag, so the true date can be a few days
        # earlier) and never let it drift later. Clients with no sync date at all
        # stay "unknown" (sunk to the bottom), never faked to today. (Ethan 7/23/26)
        _fs_key = xid or _fl_key(r.get("name", ""))
        _synced = pd.to_datetime(r.get("last_synced", ""), errors="coerce")
        _prev = pd.to_datetime(first_seen.get(_fs_key), errors="coerce") if _fs_key else pd.NaT
        _cands = [d for d in (_synced, _prev) if pd.notna(d)]
        if _cands:
            ts = min(min(_cands), _today)   # earliest-ever, capped at today; frozen
            if _fs_key:
                first_seen[_fs_key] = ts.strftime("%Y-%m-%d")
        else:
            ts = pd.NaT
        rows.append({
            "Client": r.get("name", ""),
            "Type": kind,
            "Taken By": taken_by,
            "Detected": ts.strftime("%b %d, %Y") if pd.notna(ts) else "",
            "Days Ago": int((_today - ts).days) if pd.notna(ts) else None,
            "Carrier": carrier,
            "State": state,
            "Members": members,
            "Est $/yr": round(members * _PMPM * 12),
            "Phone": phone,
            "Policy Status": status,
            "Handled": h.get("outcome", ""),
            "Exchange ID": xid,
            "_ncar": _ncar,
        })

    # Persist the frozen first-detection dates for the next run.
    try:
        _FIRST_SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIRST_SEEN_PATH.write_text(json.dumps(first_seen, indent=1))
    except Exception:
        pass

    df = pd.DataFrame(rows)
    # Appointed-state/carrier gate (Ethan's rule): only count a taken/at-risk client if
    # they're in a state AND carrier he actually works. Matches on the NORMALIZED carrier
    # (from the full issuer) against appointments.yaml — exactly what report._filter_by_appointments
    # does on the active book, so the page and the book agree. Snapshot-sourced rows (no
    # export issuer) are kept rather than risk hiding a steal. (Ethan 2026-08-17.)
    if appointments and not df.empty and "_ncar" in df.columns:
        def _appt_ok(row):
            nc = row.get("_ncar")
            if nc == "__UNKNOWN__":
                return True
            st = str(row.get("State", "")).strip().upper()
            if not st:
                return True
            kw = appointments.get(st, [])
            if not kw:
                return False            # state he doesn't work
            return any(str(k).lower() in str(nc).lower() for k in kw)
        df = df[df.apply(_appt_ok, axis=1)].reset_index(drop=True)
    df = df.drop(columns=["_ncar"], errors="ignore")
    # Fires first: taken, unhandled, NEWEST steal first (freshest = most
    # winnable). Unknown dates sink to the bottom, never masquerade as day 0.
    df["_open"] = (df["Handled"] == "").astype(int)
    df["_taken"] = (df["Type"] == "Taken").astype(int)
    df = (df.sort_values(["_taken", "_open", "Days Ago", "Est $/yr"],
                         ascending=[False, False, True, False], na_position="last")
            .drop(columns=["_open", "_taken"]).reset_index(drop=True))
    return df


_GENUINE_CANCEL = re.compile(
    r"cancel|member|request|non[- ]?payment|nonpayment|termin|delinqu|failed|unpaid|expired",
    re.I)


def _nk(first, last) -> str:
    return re.sub(r"[^a-z]", "", f"{first}{last}".lower())


def build_silent_dropoffs(all_clients, months) -> pd.DataFrame:
    """Catch the hidden-AOR pattern the scrape misses (e.g. Roderick Bell):
    a client who was ACTIVE in the last HealthSherpa export, then vanished from
    it entirely and got carrier-truth-lapsed. When an AOR is fully taken, the
    client drops off the agent's HS account, so there's no foreign policy_aor
    left to read and no scrape row — they'd quietly become a "Lapsed" write-off.

    Returns AOR-Defense-shaped rows (Type "Suspected") for those clients so they
    surface for a quick HealthSherpa verify instead of disappearing. Genuine
    cancellations (last HS status already Cancelled/Terminated, or a real cancel
    note) are excluded. Returns an empty frame when there's nothing to flag."""
    _EMPTY = pd.DataFrame(columns=[
        "Client", "Type", "Taken By", "Detected", "Days Ago", "Carrier", "State",
        "Members", "Est $/yr", "Phone", "Policy Status", "Handled", "Exchange ID"])
    if all_clients is None or all_clients.empty or not months:
        return _EMPTY

    _ACTIVE = {"Effectuated", "PendingEffectuation", "PendingFollowups"}
    latest_m = max(months)
    latest_keys, last_hs = set(), {}
    for m in sorted(months):
        df = months[m]
        if "source" in df.columns:
            df = df[df["source"].astype(str).str.lower() != "access"]
        for _, r in df.iterrows():
            k = _nk(r.get("first_name", ""), r.get("last_name", ""))
            if not k:
                continue
            last_hs[k] = {"status": str(r.get("status", "") or ""),
                          "note": str(r.get("cancel_notes", "") or "").strip()}
            if m == latest_m:
                latest_keys.add(k)

    reason = (all_clients.get("cancel_reason", pd.Series("", index=all_clients.index))
              .fillna("").astype(str))
    today = pd.Timestamp.today().normalize()
    rows = []
    for idx in all_clients.index[reason.str.startswith("Lapsed")]:
        r = all_clients.loc[idx]
        k = _nk(r.get("first_name", ""), r.get("last_name", ""))
        if not k or k in latest_keys:
            continue                       # still in the export → not a silent drop-off
        h = last_hs.get(k, {})
        if h.get("status") not in _ACTIVE:
            continue                       # last-known already cancelled → genuine
        if _GENUINE_CANCEL.search(h.get("note", "")):
            continue                       # real cancel note → genuine
        if is_plan_year_rollover(r):
            continue                       # 12/31 plan-year end with no cancel reason →
                                           # almost certainly a BAR passive renewal whose new
                                           # FFM app id isn't claimed yet, not a stolen client
        term = pd.to_datetime(r.get("term_date"), errors="coerce")
        _mn = pd.to_numeric(r.get("applicant_count"), errors="coerce")
        members = 1 if pd.isna(_mn) else max(int(_mn), 1)
        rows.append({
            "Client": f"{r.get('first_name','')} {r.get('last_name','')}".strip(),
            "Type": "Suspected",
            "Taken By": "(verify on HealthSherpa)",
            "Detected": term.strftime("%b %d, %Y") if pd.notna(term) else "",
            "Days Ago": int((today - term).days) if pd.notna(term) else None,
            "Carrier": str(r.get("carrier", ""))[:34],
            "State": str(r.get("state", "") or ""),
            "Members": members,
            "Est $/yr": round(members * _PMPM * 12),
            "Phone": str(r.get("phone", "") or ""),
            "Policy Status": "Was active — vanished from HS export",
            "Handled": "",
            "Exchange ID": str(r.get("ffm_subscriber_id", "") or r.get("ffm_app_id", "") or ""),
        })
    return pd.DataFrame(rows) if rows else _EMPTY


def alert_new_aor_changes(df, send=None) -> list:
    """Text Ethan ONCE per client, the first time they show up as CONFIRMED taken.
    Dedups by a PERMANENT, append-only set keyed by client NAME
    (data/aor_alerted.json) — so a client who drops off the export and reappears
    (silent drop-off, or confirmed via aor_changed.json) is never alerted twice.
    Exchange ID was unreliable here: it can be blank for dropped-off clients, and
    the baseline was rewritten to the current taken set each run, so churn re-fired
    the same people. Returns newly-alerted names.

    GROUND-TRUTH GATE (Ethan 2026-07-28): the Type=="Taken" set is built off
    HealthSherpa's "AOR was changed" scrape flag, which is only an early WARNING and
    frequently reconciles right back to us. Only alert when the export's policy_aor
    actually names another agent ("Taken By" populated by build_aor_defense) OR the
    report's carrier-truth set (known_aor.json) lists them. A bare "changed" flag
    whose policy_aor still = us is NOT a steal — without this, a refreshed at-risk
    scrape fired a "16 taken" alert when 15 were still his (policy_aor = Ethan) and
    only 1 (matching the upload summary) was a real switch."""
    if df is None or df.empty:
        return []

    def _flk(name):                       # first+last token key, matches build_aor_defense
        p = str(name).split()
        return re.sub(r"[^a-z]", "", (p[0] + p[-1]).lower()) if p else ""
    known_aor = _load_json(_ROOT / "data" / "known_aor.json", {})
    _known = {_flk(v) for v in known_aor.values()}

    # Apps active and credited to Ethan in the current export (Ethan 2026-11-30).
    # known_aor.json is the PREVIOUS run's taken set, so a client won back since then
    # still sits in it; when the app on their row is active and his, they are not taken.
    _his_active = set()
    try:
        _hs = pd.read_csv(_HS_PATH, dtype=str, low_memory=False).fillna("")
        _a = _hs["policy_aor"].astype(str)
        _al = _a.str.lower()
        _mine = (_a.str.contains(_ETHAN_NPN, regex=False)
                 | (_al.str.contains(_AGENT["first_name"].lower(), regex=False)
                    & _al.str.contains(_AGENT["last_name"].lower(), regex=False)))
        _his_active = {re.sub(r"\.0$", "", x.strip())
                       for x in _hs.loc[_mine & _hs["policy_status"].isin(_ACTIVE_ST), "ffm_app_id"]
                       if x.strip()}
    except Exception:
        pass

    def _row_xid(row) -> str:
        return re.sub(r"\.0$", "", str(row.get("Exchange ID", "") or "").strip()).replace("nan", "")

    def _confirmed(row) -> bool:
        # policy_aor named another agent (build set "Taken By"), or the report's
        # fully-processed carrier-truth set already lists them as taken — unless the
        # app on this row is active and his now (won back since that set was written).
        if str(row.get("Taken By", "") or "").strip():
            return True
        if _row_xid(row) and _row_xid(row) in _his_active:
            return False
        return _flk(row.get("Client", "")) in _known

    all_taken = df[df["Type"] == "Taken"]
    if all_taken.empty:
        return []
    taken = all_taken[all_taken.apply(_confirmed, axis=1)]

    cur = {}  # name-key -> display name (first occurrence wins)
    cur_ids = {}  # name-key -> Exchange ID of that row ("" when blank)
    cur_by = {}  # name-key -> that row names the other agent (policy_aor is foreign)
    for _nm, _x, _by in zip(taken["Client"], taken.get("Exchange ID", pd.Series("", index=taken.index)),
                            taken.get("Taken By", pd.Series("", index=taken.index))):
        _nk = re.sub(r"[^a-z]", "", str(_nm).lower())
        if _nk:
            cur.setdefault(_nk, _nm)
            cur_ids.setdefault(_nk, re.sub(r"\.0$", "", str(_x or "").strip()).replace("nan", ""))
            cur_by.setdefault(_nk, bool(str(_by or "").strip()) and str(_by).lower() != "nan")
    # The Exchange IDs behind each alerted name (data/aor_alerted_ids.json,
    # {name_key: [ids]}, Ethan 2026-10-28). The name-keyed set alone silences a later
    # steal of a DIFFERENT client with the same name (two same-name clients in GA/SC
    # are both his); with the ids, a known name on an id not seen before alerts.
    # Names alerted before the ids were kept have no entry: they stay silent and
    # their current id is recorded.
    ids_path = _ROOT / "data" / "aor_alerted_ids.json"
    ids_map = {k: set(v or []) for k, v in (_load_json(ids_path, {}) or {}).items()}

    def _already(k) -> bool:
        if k not in alerted:
            return False
        x = cur_ids.get(k, "")
        # A known name on an app id not seen before alerts only when THAT app's
        # policy_aor names another agent. Without it, a client's own new app (a 2027
        # renewal) re-fired the alert off the previous run's taken list (Nov 24-25).
        return not (x and ids_map.get(k) and x not in ids_map[k] and cur_by.get(k))

    alerted_path = _ROOT / "data" / "aor_alerted.json"
    first_run = not alerted_path.exists()
    alerted = set(_load_json(alerted_path, []))
    # One-time un-pollution: the pre-gate logic recorded warning-only "changed"
    # clients (policy_aor still us) as taken. Drop any previously-alerted name that
    # is currently a "Taken" WARNING but NOT ground-truth-confirmed, so a genuine
    # future steal of that same client still alerts. Confirmed names are untouched.
    _warned = {re.sub(r"[^a-z]", "", str(n).lower()) for n in all_taken["Client"]}
    alerted -= {k for k in (alerted - set(cur)) if k in _warned}

    # TRACKER CORRECTION (data/correction_pending.json, Ethan 2026-10-28): a backlog
    # the tracker only just re-sorted as taken is not a "call them today" steal. Never
    # text those; record them as alerted so they stay quiet after the marker clears.
    try:
        from tracker.correction import load_correction, match_sets, name_key
        _corr_ids, _corr_names = match_sets(load_correction())
    except Exception:
        _corr_ids, _corr_names = set(), set()
    if _corr_ids or _corr_names:
        _xid = {re.sub(r"[^a-z]", "", str(c).lower()): re.sub(r"\.0$", "", str(x or "").strip())
                for c, x in zip(taken["Client"], taken.get("Exchange ID", pd.Series("", index=taken.index)))}
        _skip = {k for k, n in cur.items()
                 if _xid.get(k, "") in _corr_ids or name_key(n) in _corr_names}
        if _skip:
            _new_skip = {k for k in _skip if not _already(k)}
            alerted |= _skip
            for k in _skip:
                if cur_ids.get(k):
                    ids_map.setdefault(k, set()).add(cur_ids[k])
            if _new_skip:
                print(f"  AOR Defense: {len(_new_skip)} tracker-correction client(s) recorded, not alerted "
                      f"(not new): {', '.join(sorted(cur[k] for k in _new_skip)[:8])}")

    new = [(k, n) for k, n in cur.items() if not _already(k)]

    _new_keys = {k for k, _ in new}
    alerted |= set(cur.keys())  # append-only: once CONFIRMED taken, never alert again
    for k in cur:
        # Record the app id behind an alert, or a foreign-AOR app. A known name's new
        # app that ISN'T foreign (their own renewal) is not recorded: it isn't taken, and
        # recording it would silence a real steal of that app later.
        if cur_ids.get(k) and (k in _new_keys or cur_by.get(k) or not ids_map.get(k)):
            ids_map.setdefault(k, set()).add(cur_ids[k])
    alerted_path.parent.mkdir(parents=True, exist_ok=True)
    alerted_path.write_text(json.dumps(sorted(alerted), indent=1))
    ids_path.write_text(json.dumps({k: sorted(v) for k, v in sorted(ids_map.items())}, indent=1))
    if first_run:
        print(f"  AOR Defense: alerted-set initialized ({len(cur)} already taken — no text).")
        return []
    if not new:
        return []

    names = [n for _, n in new]
    print(f"  AOR Defense: {len(names)} NEWLY taken by another agent → texting")
    cfg = _load_json(_ROOT / "data" / "alert_config.json", {})
    phone = cfg.get("phone") if cfg.get("lapse_alerts", True) else None
    if phone:
        shown = ", ".join(names[:8]) + (f" +{len(names) - 8} more" if len(names) > 8 else "")
        msg = (f"🚨 AOR alert: {len(names)} client(s) newly taken by another agent:\n"
               f"{shown}\nCall them today — most don't know they were switched. "
               f"Full list on the AOR Defense page.")
        try:
            if send is None:
                from tracker.digest import send_imessage as send
            send(msg, phone)
            print(f"  AOR alert texted to {phone}")
        except Exception as e:
            print(f"  (AOR alert text failed: {e})")
    return names
