"""
Approval switches: clients of Ethan's who approved ANOTHER agent on HealthSherpa
(agent authorization export, status "Not authorized - Authorized to another agent").

Ethan counts that as taken (Nov 14 2026: "I count authorized by another agent as the
same thing as take"). But policy_aor only moves once the other agent's plan exists, so
the upload text never saw these people: Nov 23-29 had 7 switches while every text
said "Lost 0". The upload text reads this module to list them.

Source: data/auth_exports/, where the downloads watcher (stage_downloads) copies every
agent_authorization-export-*.csv (the report job itself can't read ~/Downloads under
launchd). The newest ALL-STATUS file is used: an export filtered to some statuses
can't show a switch honestly (an Authorized-only file has no switches; a switches-only
file hides the "Authorized" row that cancels the duplicate-row quirk below), so only a
file holding Authorized, Pending AND Not-authorized rows counts, and one much smaller
than the all-status file before it (a search or date filter) is passed over. Every
file is checked (status column only), so Authorized-only downloads never push the last
all-status file out of view. They still count for something: an "Authorized" row in
any file NEWER than the all-status one means that person is his again.

An old all-status file can't turn a new sale or a win-back into a "switch": a switch
only counts when its time is on or after the day the person's newest active app with
him was submitted (a lead shows "another agent" before they sign with him).

Who counts (the same people Ethan counted by hand on Nov 29):
  - only clients the book counts active AND credited to him (has a plan with him;
    a lead with no plan, like Pierce Vogel or Kenneth Orr, is never "taken");
  - a person with ANY row still "Authorized" (to him) is still his. HealthSherpa
    sometimes writes an "another agent" row a second after the authorization to him
    while the person stays authorized to him (Dawn Hawkins, Sabrina Alvarado; Sherree
    Davis had it a week before her real switch). A real switch turns the Authorized
    row itself into "Authorized to another agent", and a client who comes back gets
    an Authorized row again (Morgan Ingram, David Garcia).

A "person" is one name in one state (their 2026 and 2027 apps together), so two
clients who share a name in different states are never merged.
"""
import re
import unicodedata
from pathlib import Path

import pandas as pd

SWITCHED = "Not authorized - Authorized to another agent"
AUTHORIZED = "Authorized"
_NEED = ["First Name", "Last Name", "Email", "Phone Number", "Authorization Status",
         "Last Updated", "Agent Name"]
_STAMP = re.compile(r"agent_authorization-export-\d+-(\d{8}T\d{6})")


def _key(first, last) -> str:
    """Same name key as report._text_key (the upload text's baselines)."""
    s = unicodedata.normalize("NFKD", f"{first} {last}").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", s)


def _part(v) -> str:
    s = unicodedata.normalize("NFKD", str(v or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", s)


def _phone10(v) -> str:
    d = re.sub(r"\D", "", re.sub(r"\.0$", "", str(v or "").strip()))
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    return d if len(d) == 10 else ""


def _email(v) -> str:
    e = str(v or "").strip().lower()
    return e if "@" in e and e != "nan" else ""


def _stamp(p: Path):
    """The export's own UTC stamp from its file name (falls back to the file time)."""
    m = _STAMP.search(p.name)
    if m:
        ts = pd.to_datetime(m.group(1), format="%Y%m%dT%H%M%S", errors="coerce")
        if pd.notna(ts):
            return ts.tz_localize("UTC")
    return pd.Timestamp(p.stat().st_mtime, unit="s", tz="UTC")


_MIN_FRACTION = 0.85     # an all-status file this much smaller than the one before is partial


def auth_dir() -> Path:
    import os
    if os.environ.get("TRACKER_AUTH_DIR"):
        return Path(os.environ["TRACKER_AUTH_DIR"]).expanduser()
    return Path(__file__).resolve().parent.parent / "data" / "auth_exports"


def newest_all_status_export(folder=None, agent=None):
    """(path, DataFrame, UTC stamp, newer_authorized DataFrame) for the newest usable
    all-status export, or (None, None, None, None). Skips another agent's file, a
    filtered (some-status) file, an unreadable one, and an all-status file under 85% of
    the rows of the all-status file before it. newer_authorized = the "Authorized" rows
    of every his-account file newer than the chosen one. Raises OSError when the folder
    itself can't be read (so the caller can say so instead of looking empty)."""
    folder = Path(folder) if folder is not None else auth_dir()
    if agent is None:
        from tracker.config import get_agent
        agent = get_agent()
    fn, ln = str(agent["first_name"]).lower(), str(agent["last_name"]).lower()
    if not folder.exists():
        return None, None, None, None
    names = [p for p in folder.iterdir()]          # PermissionError -> caller
    files = []
    for p in names:
        if not p.name.startswith("agent_authorization-export-") or p.suffix.lower() != ".csv":
            continue
        try:
            files.append((_stamp(p), p))
        except OSError:
            continue
    heads = []                                     # newest first: (ts, path, head, all_status)
    for ts, p in sorted(files, reverse=True):
        try:
            head = pd.read_csv(p, dtype=str, usecols=["Authorization Status", "Agent Name"]).fillna("")
        except Exception:
            continue                          # unreadable, or not an authorization export
        if head.empty:
            continue
        an = head["Agent Name"].str.lower()
        if not (an.str.contains(fn, regex=False) & an.str.contains(ln, regex=False)).all():
            continue                          # not his account's file
        st = set(head["Authorization Status"].str.strip())
        full = (AUTHORIZED in st and any(x.startswith("Pending") for x in st)
                and any(x.startswith("Not authorized") for x in st))
        heads.append((ts, p, len(head), full))
    alls = [h for h in heads if h[3]]
    for i, (ts, p, n, _) in enumerate(alls):
        older = alls[i + 1][2] if i + 1 < len(alls) else 0
        if older and n < _MIN_FRACTION * older:
            continue                          # partial (search / date filter): use an older one
        try:
            df = pd.read_csv(p, dtype=str).fillna("")
        except Exception:
            continue
        if any(c not in df.columns for c in _NEED):
            continue
        newer = []
        for ts2, p2, _, _ in heads:
            if ts2 <= ts:
                break
            try:
                d2 = pd.read_csv(p2, dtype=str).fillna("")
            except Exception:
                continue
            if all(c in d2.columns for c in _NEED):
                newer.append(d2[d2["Authorization Status"].str.strip() == AUTHORIZED][_NEED])
        newer_ok = pd.concat(newer, ignore_index=True) if newer else pd.DataFrame(columns=_NEED)
        return p, df, ts, newer_ok
    return None, None, None, None


def _persons(book_rows):
    """The book's active-and-his rows grouped into people: one name key in one state.
    {pid: {key, name, first, last, emails, phones, ids, pks}}."""
    people = {}
    for b in book_rows:
        k = b.get("key") or ""
        if not k:
            continue
        pid = f"{k}@{str(b.get('state') or '').strip().lower()}"
        p = people.setdefault(pid, {"key": k, "name": b.get("name") or k,
                                    "first": _part(b.get("first")), "last": _part(b.get("last")),
                                    "emails": set(), "phones": set(), "ids": set(), "pks": set(),
                                    "since": pd.NaT})
        em, ph = _email(b.get("email")), _phone10(b.get("phone"))
        if em:
            p["emails"].add(em)
        if ph:
            p["phones"].add(ph)
        if b.get("id"):
            p["ids"].add(str(b["id"]))
        p["pks"].update(str(x) for x in (b.get("pks") or []))
        sub = pd.to_datetime(b.get("since"), errors="coerce")
        if pd.notna(sub):
            sub = sub.tz_localize(None).normalize() if sub.tzinfo else sub.normalize()
            if pd.isna(p["since"]) or sub > p["since"]:
                p["since"] = sub
    return people


def match_switches(auth: pd.DataFrame, book_rows):
    """Tie the export's rows to the book's active-and-his clients.

    book_rows: dicts {key, name, first, last, email, phone, state, id, pks, since} —
    one per active row credited to Ethan (report._upload_summary's active_mine rows);
    since = that app's submission date.
    Returns (switched, authorized):
      switched   {pid: {key, name, at (UTC Timestamp), ids, pks}} — a person with a
                 "another agent" row and NO row still Authorized to him;
      authorized set of pids with a row Authorized to him now.
    A row belongs to a person on name + (email or phone). A row matching no one that
    way may still go to a person on email or phone + first or last name (a household
    member's contact on the record, a nickname), but only to a person with no direct
    row of any status, and only when exactly one person fits. Name alone never
    matches: two different people share names across his states."""
    people = _persons(book_rows)
    by_contact = {}
    for pid, p in people.items():
        for c in [("e", e) for e in p["emails"]] + [("p", x) for x in p["phones"]]:
            by_contact.setdefault(c, set()).add(pid)

    parsed = []
    for _, r in auth.iterrows():
        f, l = _part(r.get("First Name", "")), _part(r.get("Last Name", ""))
        k = _key(r.get("First Name", ""), r.get("Last Name", ""))
        em, ph = _email(r.get("Email", "")), _phone10(r.get("Phone Number", ""))
        cs = ([("e", em)] if em else []) + ([("p", ph)] if ph else [])
        status = str(r.get("Authorization Status", "")).strip()
        at = pd.to_datetime(r.get("Last Updated", ""), errors="coerce", utc=True)
        cand = set().union(*[by_contact.get(c, set()) for c in cs]) if cs else set()
        direct = {pid for pid in cand if people[pid]["key"] == k}
        parsed.append((f, l, cand, direct, status, at))

    rows = {}
    has_direct = set()
    for f, l, cand, direct, status, at in parsed:
        for pid in direct:
            rows.setdefault(pid, []).append((status, at))
        has_direct |= direct
    for f, l, cand, direct, status, at in parsed:
        if direct:
            continue
        fits = {pid for pid in cand - has_direct
                if (l and people[pid]["last"] == l) or (f and people[pid]["first"] == f)}
        if len(fits) == 1:
            rows.setdefault(next(iter(fits)), []).append((status, at))

    switched, authorized = {}, set()
    for pid, rs in rows.items():
        sts = [s for s, _ in rs]
        if AUTHORIZED in sts:
            authorized.add(pid)
            continue
        if SWITCHED not in sts:
            continue
        ats = [a for s, a in rs if s == SWITCHED and pd.notna(a)]
        p = people[pid]
        if ats and pd.notna(p["since"]) and \
                max(ats).tz_convert("America/Denver").tz_localize(None).normalize() < p["since"]:
            continue                          # signed with him AFTER that switch: old news
        switched[pid] = {"key": p["key"], "name": p["name"], "at": max(ats) if ats else pd.NaT,
                         "ids": sorted(p["ids"]), "pks": sorted(p["pks"])}
    return switched, authorized


def load_switches(book_rows, folder=None, agent=None):
    """(switched, authorized, file stamp) from the newest all-status export, with the
    "Authorized" rows of every newer file added (that person is his again);
    ({}, set(), None) when there's no usable file. Raises OSError when the folder
    can't be read."""
    p, df, ts, newer_ok = newest_all_status_export(folder=folder, agent=agent)
    if df is None:
        return {}, set(), None
    if newer_ok is not None and len(newer_ok):
        df = pd.concat([df[_NEED], newer_ok[_NEED]], ignore_index=True)
    sw, ok = match_switches(df, book_rows)
    return sw, ok, ts
