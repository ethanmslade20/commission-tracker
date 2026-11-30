"""
Carrier-portal truth overlay (Phase 2).

Applies a carrier's own book of business as the source of truth on top of the
HealthSherpa-built client list, for that carrier only:

  * In the carrier portal (active)         -> stays active
  * In the carrier portal (termed)         -> marked Cancelled (carrier term date)
  * NOT in the portal                       -> kept as-is (absence is NOT a term:
                                              it happens on subscriber-name
                                              mismatches, incomplete/lagging book
                                              exports, and same-day-effective plans
                                              not yet posted; cancelling on absence
                                              manufactured mass false losses —
                                              Ethan 2026-08-01)
  * In the portal but missing from tracker -> added to the active book

Real terms are always present in the book as termed/inactive rows (every carrier
export carries them), so they are still caught. HealthSherpa stays the source for
new-business / daily-tracker timing; this only adjusts the book/status side.
"""

import re
import json
import unicodedata
from pathlib import Path

import pandas as pd

from tracker.config import get_agent

_AGENT = get_agent()

# Anchor data/carrier-book paths to the repo root so the pipeline works no matter
# what the current working directory is (launchd watchers can run from anywhere;
# a relative "carrier_books" would silently not load and skip carrier truth).
_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_BOOKS = str(_ROOT / "carrier_books")

_ACTIVE = {"Effectuated", "PendingEffectuation", "PendingFollowups"}

# Remembers when each "dropped off the portal" client was FIRST detected missing,
# so their lost date ages correctly instead of resetting to today each run.
# (These clients are absent from the carrier export entirely, so no true carrier
# term date exists — first-detected is the best available proxy.)
def _load_dropped(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            return {}
    return {}


def _save_dropped(d: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, indent=2))


def _email(x) -> str:
    x = str(x).strip().lower()
    return x if "@" in x else ""


def _phone(x) -> str:
    d = re.sub(r"[^0-9]", "", str(x))
    return d[-10:] if len(d) >= 10 else ""


def _clean_id(x) -> str:
    return re.sub(r"[^0-9]", "", str(x))


def _name_key(first, last) -> str:
    s = f"{first} {last}".lower()
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s)


def _months_on_book(eff, today) -> float:
    if pd.isna(eff):
        return 0.0
    return round(max((today - eff).days, 0) / 30.44, 1)


def _ffm_mask(ac: pd.DataFrame) -> pd.Series:
    """Rows carrier-truth is allowed to reconcile.

    State-based-marketplace clients (source == "access": Get Covered IL, GA
    Access, etc.) enroll OFF the FFM broker portal, so they never appear in the
    carrier's FFM export — reconciling them would wrongly cancel every one.
    Exclude them; everything else (FFM/HealthSherpa, legacy untagged) is fair game.
    """
    if "source" in ac.columns:
        return ac["source"].astype(str).str.lower() != "access"
    return pd.Series(True, index=ac.index)


def apply_ambetter_truth(all_clients: pd.DataFrame,
                         carrier_books_dir: str = _DEFAULT_BOOKS,
                         today=None):
    """Return (adjusted_all_clients, summary_dict). No-op if no Ambetter book."""
    today = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    book = Path(carrier_books_dir) / "ambetter.csv"
    if all_clients.empty or not book.exists():
        return all_clients, {"applied": False}

    amb = pd.read_csv(book)
    amb["sid"] = amb["Exchange Subscriber ID"].apply(_clean_id)
    amb["nm"] = amb.apply(lambda r: _name_key(r["Insured First Name"], r["Insured Last Name"]), axis=1)
    amb["eff"] = pd.to_datetime(amb["Policy Effective Date"], errors="coerce")
    amb["term"] = pd.to_datetime(amb["Policy Term Date"], errors="coerce")
    # Broker Effective Date = when the agent became broker of record. This is the
    # TRUE "how long I've had this client" date — the policy can predate the
    # relationship by years (inherited / agent-of-record transfers).
    amb["bed"] = pd.to_datetime(amb["Broker Effective Date"], errors="coerce")
    # Earliest broker date per client (a renewal can produce multiple rows). Not one after
    # today: the book lists policies he only becomes broker of on 1/1, and a future date
    # would make a client he has now read as "his since 2027", 0 months on book.
    _bed_now = amb["bed"].where(~(amb["bed"] > today))
    bed_by_sid = _bed_now[amb["sid"] != ""].groupby(amb["sid"]).min().to_dict()
    bed_by_nm = _bed_now.groupby(amb["nm"]).min().to_dict()
    amb["termed"] = amb["term"] < today
    amb_active, amb_termed = amb[~amb["termed"]], amb[amb["termed"]]

    aa_sid, aa_nm = set(amb_active["sid"]) - {""}, set(amb_active["nm"])
    at_sid, at_nm = set(amb_termed["sid"]) - {""}, set(amb_termed["nm"])

    ac = all_clients.copy()
    if "term_estimated" not in ac.columns:
        ac["term_estimated"] = False
    ac["_sid"] = ac["ffm_subscriber_id"].apply(_clean_id) if "ffm_subscriber_id" in ac.columns else ""
    ac["_nm"] = ac.apply(lambda r: _name_key(r.get("first_name", ""), r.get("last_name", "")), axis=1)
    ac["_eff"] = pd.to_datetime(ac.get("effective_date"), errors="coerce")
    # The report passes one row per person, whose effective_date is the EARLIEST of their
    # plans; current_effective is the plan they are on now.
    ac["_ceff"] = (pd.to_datetime(ac["current_effective"], errors="coerce")
                   if "current_effective" in ac.columns else ac["_eff"]).fillna(ac["_eff"])
    is_amb = ac["carrier"].astype(str).str.contains("ambetter", case=False, na=False)
    is_active = ac["status"].isin(_ACTIVE)
    is_ffm = _ffm_mask(ac)

    dropped = _load_dropped((_ROOT / "data" / "ambetter_dropped.json"))
    today_iso = today.strftime("%Y-%m-%d")

    n_cancel_termed = n_cancel_dropped = n_protected = n_absent_kept = 0
    for idx in ac.index[is_amb & is_active & is_ffm]:
        sid, nm = ac.at[idx, "_sid"], ac.at[idx, "_nm"]
        if (sid and sid in aa_sid) or nm in aa_nm:
            continue  # confirmed active in portal
        eff = ac.at[idx, "_eff"]
        tmatch = amb_termed[((amb_termed["sid"] == sid) & bool(sid)) | (amb_termed["nm"] == nm)]
        # A plan that hasn't started can only be ended by a term on or after its start
        # (Ambetter cancelling it before it begins). One that ended earlier is an older
        # policy of the same person: a 2026 plan that lapsed in May says nothing about the
        # 1/1/2027 enrollment HealthSherpa now has (Nov 2 2026, a TN client the fresh book
        # would have false-cancelled). Plans already running keep the old rule: a 2026
        # client whose only Ambetter policy ended 12/31/2025 is not his on the books.
        ceff = ac.at[idx, "_ceff"]
        if pd.notna(ceff) and ceff > today:
            tmatch = tmatch[~(tmatch["term"] < ceff)]
        if not tmatch.empty:
            ac.at[idx, "status"] = "Cancelled"          # portal says termed
            if "term_date" in ac.columns and pd.notna(tmatch["term"].min()):
                ac.at[idx, "term_date"] = tmatch["term"].min()
            n_cancel_termed += 1
        elif pd.notna(eff) and eff > today:
            n_protected += 1                            # safety net: new sale, not yet in portal
        else:
            # ABSENT from the book — do NOT cancel. Absence is unreliable: the
            # plan may be under a different household member (subscriber-name
            # mismatch), the book export may be incomplete/lagging, or a same-day
            # effective plan may not be posted yet (eff > today is strict, so an
            # 8/1 plan checked on 8/1 lands here). A REAL term always appears in
            # the book as termed (handled above), so cancelling on mere absence
            # only manufactures false losses. Keep the HealthSherpa status.
            # (Ethan 2026-08-01 — mass false-lapse from book absence/name mismatch)
            n_absent_kept += 1

    _save_dropped(dropped, (_ROOT / "data" / "ambetter_dropped.json"))

    # Add portal-active clients the tracker doesn't have
    t_sid = set(ac.loc[is_amb, "_sid"]) - {""}
    t_nm = set(ac.loc[is_amb, "_nm"])
    missing = amb_active[~amb_active["sid"].isin(t_sid) & ~amb_active["nm"].isin(t_nm)]
    # Not before the plan, or his part in it, has started: from November the book lists
    # next year's renewals (Nov 2 2026: 16 rows starting 1/1/2027, 9 of them people
    # active on Cigna/Molina today), which would count as active Ambetter clients now.
    # The first book pulled after the start date adds them, if HealthSherpa still lacks them.
    missing = missing[~(missing["eff"] > today) & ~(missing["bed"] > today)]
    new_rows = []
    for _, r in missing.iterrows():
        eff = r["eff"]
        new_rows.append({
            "first_name": r["Insured First Name"],
            "last_name": r["Insured Last Name"],
            "carrier": "Ambetter",
            "effective_date": eff,
            "term_date": pd.NaT,
            "status": "Effectuated",
            "state": r.get("State"),
            "ffm_app_id": "",
            "ffm_subscriber_id": r["sid"],
            "net_premium": pd.to_numeric(r.get("Member Responsibility"), errors="coerce"),
            "applicant_count": pd.to_numeric(r.get("Number of Members"), errors="coerce"),
            "months_on_book": _months_on_book(eff, today),
            "broker_effective_date": r["bed"],
            # Book rows are by definition under the broker's own NPN. Leaving
            # policy_aor blank stringifies to "nan" downstream, which the AOR
            # detectors read as a FOREIGN agent → false "taken by another
            # agent" alerts (Redd kids, 2026-07-06).
            "policy_aor": f"{r.get('Broker Name', _AGENT['name'])} (NPN: {r.get('Broker NPN', _AGENT['npn'])})",
        })

    # Stamp the broker-of-record date onto existing Ambetter rows (true tenure
    # start). Match on subscriber ID first, fall back to name.
    if "broker_effective_date" not in ac.columns:
        ac["broker_effective_date"] = pd.NaT
    _bed = ac["_sid"].map(bed_by_sid)
    _bed = _bed.where(_bed.notna(), ac["_nm"].map(bed_by_nm))
    ac.loc[is_amb, "broker_effective_date"] = pd.to_datetime(_bed[is_amb], errors="coerce")

    ac = ac.drop(columns=["_sid", "_nm", "_eff", "_ceff"])
    if new_rows:
        ac = pd.concat([ac, pd.DataFrame(new_rows)], ignore_index=True)

    summary = {
        "applied": True,
        "portal_active": len(amb_active),
        "portal_termed": len(amb_termed),
        "cancelled_termed": n_cancel_termed,
        "cancelled_dropped": n_cancel_dropped,   # always 0 now (absence no longer cancels)
        "absent_kept": n_absent_kept,
        "protected_new_sales": n_protected,
        "added_from_portal": len(new_rows),
    }
    return ac, summary


# ── Oscar ─────────────────────────────────────────────────────────────────────
# Oscar's export has an explicit "Policy status" (Inactive = lapsed; everything
# else = in force) but no FFM subscriber ID, so match by name / email / phone.
_OSCAR_INACTIVE = {"Inactive"}


def apply_oscar_truth(all_clients: pd.DataFrame,
                      carrier_books_dir: str = _DEFAULT_BOOKS,
                      today=None):
    """Return (adjusted_all_clients, summary_dict). No-op if no Oscar book."""
    today = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    book = Path(carrier_books_dir) / "oscar.csv"
    if all_clients.empty or not book.exists():
        return all_clients, {"applied": False}

    o = pd.read_csv(book)
    o["nm"] = o["Member name"].apply(
        lambda n: _name_key(*str(n).split(" ", 1)) if " " in str(n) else _name_key(n, ""))
    o["em"] = o["Email"].apply(_email)
    o["ph"] = o["Phone number"].apply(_phone)
    o["start"] = pd.to_datetime(o["Coverage start date"], errors="coerce")
    o["end"] = pd.to_datetime(o["Coverage end date"], errors="coerce")
    o_active = o[~o["Policy status"].isin(_OSCAR_INACTIVE)]
    o_inact = o[o["Policy status"].isin(_OSCAR_INACTIVE)]

    def _keys(df):
        return set(df["nm"]) | (set(df["em"]) - {""}) | (set(df["ph"]) - {""})

    aa, ii = _keys(o_active), _keys(o_inact)

    ac = all_clients.copy()
    if "term_estimated" not in ac.columns:
        ac["term_estimated"] = False
    ac["_nm"] = ac.apply(lambda r: _name_key(r.get("first_name", ""), r.get("last_name", "")), axis=1)
    ac["_em"] = ac["email"].apply(_email) if "email" in ac.columns else ""
    ac["_ph"] = ac["phone"].apply(_phone) if "phone" in ac.columns else ""
    ac["_eff"] = pd.to_datetime(ac.get("effective_date"), errors="coerce")
    is_osc = ac["carrier"].astype(str).str.contains("oscar", case=False, na=False)
    is_active = ac["status"].isin(_ACTIVE)
    is_ffm = _ffm_mask(ac)

    def _match(nm, em, ph, S):
        return bool(nm in S or (em in S if em else False) or (ph in S if ph else False))

    dropped = _load_dropped((_ROOT / "data" / "oscar_dropped.json"))
    today_iso = today.strftime("%Y-%m-%d")
    n_cancel_inactive = n_cancel_dropped = n_protected = n_absent_kept = 0

    for idx in ac.index[is_osc & is_active & is_ffm]:
        nm, em, ph = ac.at[idx, "_nm"], ac.at[idx, "_em"], ac.at[idx, "_ph"]
        if _match(nm, em, ph, aa):
            continue  # active in Oscar portal
        eff = ac.at[idx, "_eff"]
        if _match(nm, em, ph, ii):
            ac.at[idx, "status"] = "Cancelled"
            m = o_inact[(o_inact["nm"] == nm) | (o_inact["em"] == em) | (o_inact["ph"] == ph)]
            if not m.empty and "term_date" in ac.columns and pd.notna(m.iloc[0]["end"]):
                ac.at[idx, "term_date"] = m.iloc[0]["end"]
            n_cancel_inactive += 1
        elif pd.notna(eff) and eff > today:
            n_protected += 1
        else:
            # ABSENT from the book — do NOT cancel (see Ambetter note). A real
            # Oscar term shows as "Inactive" above; mere absence is a name/email/
            # phone match-miss or a lagging export, not a loss. Keep HS status.
            n_absent_kept += 1

    _save_dropped(dropped, (_ROOT / "data" / "oscar_dropped.json"))

    # Add Oscar-active clients the tracker lacks
    t_keys = set(ac["_nm"]) | (set(ac["_em"]) - {""}) | (set(ac["_ph"]) - {""})
    missing = o_active[o_active.apply(
        lambda r: not _match(r["nm"], r["em"], r["ph"], t_keys), axis=1)]
    # Not before the plan has started (same rule as Ambetter): from November the book
    # lists next year's "Paid/Unpaid binder" rows starting 1/1, which would count as
    # active clients now. The first book pulled after the start date adds them, if
    # HealthSherpa still lacks them. (Ethan 2026-11-30)
    _later = missing["start"] > today
    n_not_started = int(_later.sum())
    missing = missing[~_later]
    new_rows = []
    for _, r in missing.iterrows():
        eff = r["start"]
        status = "PendingEffectuation" if str(r.get("Policy status")) == "Unpaid binder" else "Effectuated"
        fn = str(r["Member name"]).split(" ", 1)
        new_rows.append({
            "first_name": fn[0],
            "last_name": fn[1] if len(fn) > 1 else "",
            "carrier": "Oscar",
            "effective_date": eff,
            "term_date": pd.NaT,
            "status": status,
            "state": r.get("State"),
            "ffm_app_id": "",
            "net_premium": pd.to_numeric(str(r.get("Premium amount", "")).replace("$", "").replace(",", ""), errors="coerce"),
            "applicant_count": pd.to_numeric(r.get("Lives"), errors="coerce"),
            "months_on_book": _months_on_book(eff, today),
            "email": r.get("Email"),
            "phone": r.get("Phone number"),
        })

    ac = ac.drop(columns=["_nm", "_em", "_ph", "_eff"])
    if new_rows:
        ac = pd.concat([ac, pd.DataFrame(new_rows)], ignore_index=True)

    return ac, {
        "applied": True,
        "portal_active": len(o_active),
        "portal_inactive": len(o_inact),
        "cancelled_inactive": n_cancel_inactive,
        "cancelled_dropped": n_cancel_dropped,   # always 0 now (absence no longer cancels)
        "absent_kept": n_absent_kept,
        "protected_new_sales": n_protected,
        "added_from_portal": len(new_rows),
        "not_started": n_not_started,
    }


# ── UnitedHealthcare ──────────────────────────────────────────────────────────
# UHC export: one row per MEMBER, planStatus A=active / I=inactive(lapsed),
# grouped into policies by "IFP - FFM APP ID". No subscriber ID that matches
# HealthSherpa and no coverage dates, so match by name/phone and use the
# tracker's own effective date for the new-sale safety net.
def apply_uhc_truth(all_clients: pd.DataFrame,
                    carrier_books_dir: str = _DEFAULT_BOOKS,
                    today=None):
    """Return (adjusted_all_clients, summary_dict). No-op if no UHC book."""
    today = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    book = Path(carrier_books_dir) / "uhc_source.xlsx"
    if all_clients.empty or not book.exists():
        return all_clients, {"applied": False}

    u = pd.read_excel(book, header=2).dropna(subset=["memberFirstName", "memberLastName"])
    u["nm"] = u.apply(lambda r: _name_key(r["memberFirstName"], r["memberLastName"]), axis=1)
    u["ph"] = u["memberPhone"].apply(_phone)
    u["aid"] = u["IFP - FFM APP ID"].apply(_clean_id)
    ua, ui = u[u["planStatus"] == "A"], u[u["planStatus"] == "I"]

    A = set(ua["nm"]) | (set(ua["ph"]) - {""})
    I = set(ui["nm"]) | (set(ui["ph"]) - {""})

    ac = all_clients.copy()
    if "term_estimated" not in ac.columns:
        ac["term_estimated"] = False
    ac["_nm"] = ac.apply(lambda r: _name_key(r.get("first_name", ""), r.get("last_name", "")), axis=1)
    ac["_ph"] = ac["phone"].apply(_phone) if "phone" in ac.columns else ""
    ac["_eff"] = pd.to_datetime(ac.get("effective_date"), errors="coerce")
    is_uhc = ac["carrier"].astype(str).str.contains("united", case=False, na=False)
    is_active = ac["status"].isin(_ACTIVE)
    is_ffm = _ffm_mask(ac)

    def _m(nm, ph, S):
        return bool(nm in S or (ph in S if ph else False))

    dropped = _load_dropped((_ROOT / "data" / "uhc_dropped.json"))
    today_iso = today.strftime("%Y-%m-%d")
    n_lapsed = n_dropped = n_protected = n_absent_kept = 0

    for idx in ac.index[is_uhc & is_active & is_ffm]:
        nm, ph = ac.at[idx, "_nm"], ac.at[idx, "_ph"]
        if _m(nm, ph, A):
            continue  # active in UHC
        eff = ac.at[idx, "_eff"]
        if _m(nm, ph, I):
            ac.at[idx, "status"] = "Cancelled"          # UHC marks inactive
            key = ph or nm
            first_seen = dropped.setdefault(key, today_iso)
            if "term_date" in ac.columns:
                ac.at[idx, "term_date"] = pd.Timestamp(first_seen)
            ac.at[idx, "term_estimated"] = True
            n_lapsed += 1
        elif pd.notna(eff) and eff > today:
            n_protected += 1                            # new sale not yet in UHC export
        else:
            # ABSENT from the book — do NOT cancel (see Ambetter note). UHC lists
            # inactive members explicitly ("I", handled above); the UHC export is
            # one row PER MEMBER, so a dependent-only name miss or a lagging
            # export drops a still-active policyholder here. Keep HS status.
            n_absent_kept += 1

    _save_dropped(dropped, (_ROOT / "data" / "uhc_dropped.json"))

    # Add UHC-active business missing from tracker, grouped into policies by App ID
    t_keys = set(ac["_nm"]) | (set(ac["_ph"]) - {""})
    miss = ua[ua.apply(lambda r: not _m(r["nm"], r["ph"], t_keys), axis=1)].copy()
    miss["grp"] = miss.apply(lambda r: r["aid"] if r["aid"] else f"solo_{r.name}", axis=1)
    new_rows = []
    for _, g in miss.groupby("grp"):
        rep = g.iloc[0]
        new_rows.append({
            "first_name": rep["memberFirstName"],
            "last_name": rep["memberLastName"],
            "carrier": "UnitedHealthcare",
            "effective_date": pd.NaT,
            "term_date": pd.NaT,
            "status": "Effectuated",
            "state": rep.get("memberState"),
            "ffm_app_id": "",
            "applicant_count": len(g),
            "months_on_book": 0.0,
            "phone": rep.get("memberPhone"),
        })

    ac = ac.drop(columns=["_nm", "_ph", "_eff"])
    if new_rows:
        ac = pd.concat([ac, pd.DataFrame(new_rows)], ignore_index=True)

    return ac, {
        "applied": True,
        "portal_active_members": len(ua),
        "portal_inactive_members": len(ui),
        "cancelled_lapsed": n_lapsed,
        "cancelled_dropped": n_dropped,   # always 0 now (absence no longer cancels)
        "absent_kept": n_absent_kept,
        "protected_new_sales": n_protected,
        "added_policies": len(new_rows),
    }


# ── Anthem / Wellpoint ────────────────────────────────────────────────────────
# Anthem (Producer Toolbox) export: explicit Status (Active / Future Active /
# Inactive) + Cancellation Date + Effective Date. Name is "Last, First"; no
# phone/email/ID/group size, so match by name + state and assume 1 member.
def _split_lastfirst(name):
    n = str(name)
    if "," in n:
        last, first = n.split(",", 1)
        fp = first.strip().split()
        return (fp[0] if fp else ""), last.strip()
    return n, ""


def apply_anthem_truth(all_clients: pd.DataFrame,
                       carrier_books_dir: str = _DEFAULT_BOOKS,
                       today=None):
    """Return (adjusted_all_clients, summary_dict). No-op if no Anthem book."""
    today = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    book = Path(carrier_books_dir) / "anthem.csv"
    if all_clients.empty or not book.exists():
        return all_clients, {"applied": False}

    a = pd.read_csv(book, skiprows=1)
    fn_ln = a["Client Name"].apply(_split_lastfirst)
    a["nm"] = [(_name_key(f, l)) for f, l in fn_ln]
    a["st"] = a["State"].astype(str).str.upper()
    a["key"] = list(zip(a["nm"], a["st"]))
    a["cancel"] = pd.to_datetime(a["Cancellation Date"], errors="coerce")
    a["eff"] = pd.to_datetime(a["Effective Date"], errors="coerce")
    a_act = a[a["Status"].isin(["Active", "Future Active"])]
    a_in = a[a["Status"] == "Inactive"]
    A, I = set(a_act["key"]), set(a_in["key"])

    ac = all_clients.copy()
    if "term_estimated" not in ac.columns:
        ac["term_estimated"] = False
    ac["_k"] = ac.apply(lambda r: (_name_key(r.get("first_name", ""), r.get("last_name", "")),
                                   str(r.get("state") or "").upper()), axis=1)
    ac["_eff"] = pd.to_datetime(ac.get("effective_date"), errors="coerce")
    is_anth = ac["carrier"].astype(str).str.contains("anthem|wellpoint", case=False, na=False, regex=True)
    is_active = ac["status"].isin(_ACTIVE)
    is_ffm = _ffm_mask(ac)

    dropped = _load_dropped((_ROOT / "data" / "anthem_dropped.json"))
    today_iso = today.strftime("%Y-%m-%d")
    n_lapsed = n_dropped = n_protected = n_absent_kept = 0

    for idx in ac.index[is_anth & is_active & is_ffm]:
        k = ac.at[idx, "_k"]
        if k in A:
            continue
        eff = ac.at[idx, "_eff"]
        if k in I:
            ac.at[idx, "status"] = "Cancelled"
            m = a_in[a_in["key"] == k]
            if not m.empty and "term_date" in ac.columns and pd.notna(m.iloc[0]["cancel"]):
                ac.at[idx, "term_date"] = m.iloc[0]["cancel"]
            n_lapsed += 1
        elif pd.notna(eff) and eff > today:
            n_protected += 1
        else:
            # ABSENT from the book — do NOT cancel (see Ambetter note). Anthem is
            # matched by name+state only (no ID/phone/email), so a plan under a
            # different household member, a "Last, First" parsing quirk, or a
            # lagging export lands a still-active client here. Inactive clients
            # are listed explicitly (handled above). Keep HS status.
            n_absent_kept += 1

    _save_dropped(dropped, (_ROOT / "data" / "anthem_dropped.json"))

    t_keys = set(ac["_k"])
    miss = a_act[~a_act["key"].isin(t_keys)]
    # Not before the plan has started (same rule as Ambetter): from November the book
    # lists next year's plans as "Future Active" (Nov 30 2026: 14 rows starting
    # 1/1/2027, 5 of them not in HealthSherpa), which would count as active clients
    # now. The first book pulled after the start date adds them, if the tracker
    # still lacks them. (Ethan 2026-11-30)
    _later = miss["eff"] > today
    n_not_started = int(_later.sum())
    miss = miss[~_later]
    new_rows = []
    for _, r in miss.iterrows():
        f, l = _split_lastfirst(r["Client Name"])
        eff = r["eff"]
        new_rows.append({
            "first_name": f, "last_name": l, "carrier": "Anthem/Wellpoint",
            "effective_date": eff, "term_date": pd.NaT,
            "status": "Effectuated", "state": r.get("State"), "ffm_app_id": "",
            "applicant_count": 1, "months_on_book": _months_on_book(eff, today),
        })

    ac = ac.drop(columns=["_k", "_eff"])
    if new_rows:
        ac = pd.concat([ac, pd.DataFrame(new_rows)], ignore_index=True)

    return ac, {
        "applied": True,
        "portal_active": len(a_act), "portal_inactive": len(a_in),
        "cancelled_lapsed": n_lapsed, "cancelled_dropped": n_dropped,   # dropped always 0 now
        "absent_kept": n_absent_kept,
        "protected_new_sales": n_protected, "added_policies": len(new_rows),
        "not_started": n_not_started,
    }


# ── Cigna ───────────────────────────────────────────────────────────────────
# Cigna's "Book of Business" export has an explicit Policy Status (Active = in
# force) plus a Termination Date, but its "Subscriber ID (Detail Case #)" is a
# Cigna internal case number, NOT the FFM subscriber ID — so match by name /
# email / phone like Oscar. Clients are on-exchange, so _ffm_mask applies.
_CIGNA_ACTIVE_STATUS = {"active", "future active", "pending", "effectuated"}


def apply_cigna_truth(all_clients: pd.DataFrame,
                      carrier_books_dir: str = _DEFAULT_BOOKS,
                      today=None):
    """Return (adjusted_all_clients, summary_dict). No-op if no Cigna book."""
    today = pd.Timestamp(today) if today else pd.Timestamp.today().normalize()
    book = Path(carrier_books_dir) / "cigna.xlsx"
    if all_clients.empty or not book.exists():
        return all_clients, {"applied": False}

    c = pd.read_excel(book)
    c["nm"] = c.apply(lambda r: _name_key(r.get("Primary First Name", ""),
                                          r.get("Primary Last Name", "")), axis=1)
    c["em"] = c["Customer Email Address"].apply(_email) if "Customer Email Address" in c.columns else ""
    c["ph"] = c["Customer Phone Number"].apply(_phone) if "Customer Phone Number" in c.columns else ""
    c["start"] = pd.to_datetime(c.get("Effective Date"), errors="coerce")
    c["end"] = pd.to_datetime(c.get("Termination Date"), errors="coerce")
    _st = c["Policy Status"].astype(str).str.strip().str.lower()
    # Termed = status isn't an active one, OR the policy is past its term date.
    _termed = (~_st.isin(_CIGNA_ACTIVE_STATUS)) | (c["end"].notna() & (c["end"] < today))
    c_active, c_inact = c[~_termed], c[_termed]

    def _keys(df):
        return set(df["nm"]) | (set(df["em"]) - {""}) | (set(df["ph"]) - {""})

    aa, ii = _keys(c_active), _keys(c_inact)

    ac = all_clients.copy()
    if "term_estimated" not in ac.columns:
        ac["term_estimated"] = False
    ac["_nm"] = ac.apply(lambda r: _name_key(r.get("first_name", ""), r.get("last_name", "")), axis=1)
    ac["_em"] = ac["email"].apply(_email) if "email" in ac.columns else ""
    ac["_ph"] = ac["phone"].apply(_phone) if "phone" in ac.columns else ""
    ac["_eff"] = pd.to_datetime(ac.get("effective_date"), errors="coerce")
    is_cig = ac["carrier"].astype(str).str.contains("cigna", case=False, na=False)
    is_active = ac["status"].isin(_ACTIVE)
    is_ffm = _ffm_mask(ac)

    def _match(nm, em, ph, S):
        return bool(nm in S or (em in S if em else False) or (ph in S if ph else False))

    dropped = _load_dropped((_ROOT / "data" / "cigna_dropped.json"))
    today_iso = today.strftime("%Y-%m-%d")
    n_cancel_inactive = n_cancel_dropped = n_protected = n_absent_kept = 0

    for idx in ac.index[is_cig & is_active & is_ffm]:
        nm, em, ph = ac.at[idx, "_nm"], ac.at[idx, "_em"], ac.at[idx, "_ph"]
        if _match(nm, em, ph, aa):
            continue  # active in the Cigna book
        eff = ac.at[idx, "_eff"]
        if _match(nm, em, ph, ii):
            ac.at[idx, "status"] = "Cancelled"
            m = c_inact[(c_inact["nm"] == nm) | (c_inact["em"] == em) | (c_inact["ph"] == ph)]
            if not m.empty and "term_date" in ac.columns and pd.notna(m.iloc[0]["end"]):
                ac.at[idx, "term_date"] = m.iloc[0]["end"]
            n_cancel_inactive += 1
        elif pd.notna(eff) and eff > today:
            n_protected += 1                            # new sale not yet in book
        else:
            # ABSENT from the book — do NOT cancel (see Ambetter note). A real
            # Cigna term shows as a non-active Policy Status / past Termination
            # Date above; mere absence is a name/email/phone match-miss or a
            # lagging export, not a loss. Keep HS status.
            n_absent_kept += 1

    _save_dropped(dropped, (_ROOT / "data" / "cigna_dropped.json"))

    # Add Cigna-active clients the tracker doesn't have
    t_keys = set(ac["_nm"]) | (set(ac["_em"]) - {""}) | (set(ac["_ph"]) - {""})
    missing = c_active[c_active.apply(
        lambda r: not _match(r["nm"], r["em"], r["ph"], t_keys), axis=1)]
    # Not before the plan has started (same rule as Ambetter). (Ethan 2026-11-30)
    _later = missing["start"] > today
    n_not_started = int(_later.sum())
    missing = missing[~_later]
    new_rows = []
    for _, r in missing.iterrows():
        eff = r["start"]
        new_rows.append({
            "first_name": r.get("Primary First Name"),
            "last_name": r.get("Primary Last Name"),
            "carrier": "Cigna",
            "effective_date": eff,
            "term_date": pd.NaT,
            "status": "Effectuated",
            "state": r.get("State"),
            "ffm_app_id": "",
            "net_premium": pd.to_numeric(r.get("Premium - Customer Responsibility"), errors="coerce"),
            "applicant_count": 1,
            "months_on_book": _months_on_book(eff, today),
            "email": r.get("Customer Email Address"),
            "phone": r.get("Customer Phone Number"),
            # Book rows are under the broker's own NPN; a blank policy_aor
            # stringifies to "nan" and trips false "taken by another agent"
            # alerts, so stamp the agent explicitly (same as Ambetter).
            "policy_aor": f"{_AGENT['name']} (NPN: {_AGENT['npn']})",
        })

    ac = ac.drop(columns=["_nm", "_em", "_ph", "_eff"])
    if new_rows:
        ac = pd.concat([ac, pd.DataFrame(new_rows)], ignore_index=True)

    return ac, {
        "applied": True,
        "portal_active": len(c_active),
        "portal_inactive": len(c_inact),
        "cancelled_inactive": n_cancel_inactive,
        "cancelled_dropped": n_cancel_dropped,   # always 0 now (absence no longer cancels)
        "absent_kept": n_absent_kept,
        "protected_new_sales": n_protected,
        "added_from_portal": len(new_rows),
        "not_started": n_not_started,
    }
