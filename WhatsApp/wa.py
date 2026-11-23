#!/usr/bin/env python3
"""Read-only reader for WhatsApp Desktop (macOS) local message DB.

Usage:
  wa.py chats [-n 30] [--unread]
  wa.py read <chat name or JID substring> [-n 50] [--since YYYY-MM-DD]
  wa.py search <text> [-n 30] [--chat <substr>]
  wa.py watch [--chat <substr>] [-i 10] [--mine]   # stream new messages, Ctrl-C to stop
  wa.py --json ...        (JSON output, pipe to jq)

Works on a temp snapshot of the DB; the original is never opened or modified.
"""
import argparse
import atexit
import json
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SRC = Path.home() / "Library/Group Containers/group.net.whatsapp.WhatsApp.shared"
APPLE_EPOCH = 978307200  # Core Data timestamps are seconds since 2001-01-01


_TMPDIRS: list[Path] = []


def _cleanup() -> None:
    while _TMPDIRS:
        shutil.rmtree(_TMPDIRS.pop(), ignore_errors=True)


atexit.register(_cleanup)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # so atexit cleanup runs


def snapshot() -> sqlite3.Connection:
    if not (SRC / "ChatStorage.sqlite").exists():
        sys.exit(f"WhatsApp DB not found at {SRC}")
    tmp = Path(tempfile.mkdtemp(prefix="wa_"))
    _TMPDIRS.append(tmp)
    try:
        # Copy -wal/-shm too so recent messages are included.
        for pat in ("ChatStorage.sqlite*", "ContactsV2.sqlite*", "LID.sqlite*"):
            for f in SRC.glob(pat):
                shutil.copy2(f, tmp / f.name)
    except PermissionError:
        sys.exit("Permission denied. Grant your terminal Full Disk Access "
                 "(System Settings > Privacy & Security).")
    con = sqlite3.connect(f"file:{tmp / 'ChatStorage.sqlite'}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    build_names(tmp)
    return con


NAMES: dict[str, str] = {}  # JID (@lid or @s.whatsapp.net) -> display name


def _rows(path: Path, sql: str):
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        return c.execute(sql).fetchall()
    except sqlite3.Error:
        return []  # sender names are best-effort; never fail the read over them


def build_names(tmp: Path) -> None:
    """Lowest priority first so higher-priority sources overwrite."""
    # 1. names other people chose for themselves (profile push names)
    for jid, pn in _rows(tmp / "ChatStorage.sqlite", "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME"):
        if jid and pn:
            NAMES[jid] = pn
    # 2. your own address-book names win; index by both LID and phone JID
    for full, lid, wa in _rows(tmp / "ContactsV2.sqlite",
                               "SELECT ZFULLNAME, ZLID, ZWHATSAPPID FROM ZWAADDRESSBOOKCONTACT"):
        if not full:
            continue
        for j in (lid, wa):
            if j:
                NAMES[j] = full
        # LID rows may be stored without the suffix
        if lid and "@" not in lid:
            NAMES[f"{lid}@lid"] = full
    # 3. bridge LID <-> phone so a @lid member resolves to a saved contact
    for lid, phone in _rows(tmp / "LID.sqlite", "SELECT ZLID, ZPHONENUMBER FROM ZWAPHONENUMBERLIDPAIR"):
        if not (lid and phone):
            continue
        lid_j = lid if "@" in lid else f"{lid}@lid"
        pj = phone.lstrip("+")
        pj = pj if "@" in pj else f"{pj}@s.whatsapp.net"
        if pj in NAMES and (lid_j not in NAMES):
            NAMES[lid_j] = NAMES[pj]
        elif lid_j in NAMES and pj not in NAMES:
            NAMES[pj] = NAMES[lid_j]


def ts(v) -> str:
    if v is None:
        return "?"
    return datetime.fromtimestamp(v + APPLE_EPOCH).strftime("%Y-%m-%d %H:%M")


def to_apple(date_str: str) -> float:
    return datetime.strptime(date_str, "%Y-%m-%d").timestamp() - APPLE_EPOCH


def sender(r, chat_name) -> str:
    if r["ZISFROMME"]:
        return "me"
    mjid = r["MJID"]
    if mjid:  # group message: resolve the actual author
        if mjid in NAMES:
            return NAMES[mjid]
        return mjid.split("@")[0]  # unresolved: show the bare number/LID, not a blob
    return chat_name  # 1:1 chat: the other party is the chat itself


def body(r) -> str:
    # Non-text messages (images, voice, etc.) have no ZTEXT.
    return r["ZTEXT"] if r["ZTEXT"] else f"[non-text message type {r['ZMESSAGETYPE']}]"


def cmd_chats(con, a):
    q = ("SELECT c.ZPARTNERNAME, c.ZCONTACTJID, c.ZLASTMESSAGEDATE, c.ZUNREADCOUNT, "
         "(SELECT ZTEXT FROM ZWAMESSAGE m WHERE m.ZCHATSESSION=c.Z_PK AND m.ZTEXT IS NOT NULL "
         "ORDER BY m.ZMESSAGEDATE DESC LIMIT 1) AS ZLASTMESSAGETEXT "
         "FROM ZWACHATSESSION c WHERE c.ZREMOVED=0 AND c.ZLASTMESSAGEDATE < 1e9 ")
    if a.unread:
        q += "AND c.ZUNREADCOUNT>0 "
    q += "ORDER BY c.ZLASTMESSAGEDATE DESC LIMIT ?"
    rows = [dict(r) for r in con.execute(q, (a.n,))]
    if a.json:
        return print(json.dumps(rows, indent=2, default=str))
    for r in rows:
        name = r["ZPARTNERNAME"] or r["ZCONTACTJID"]
        unread = f" ({r['ZUNREADCOUNT']} unread)" if r["ZUNREADCOUNT"] else ""
        last = (r["ZLASTMESSAGETEXT"] or "").replace("\n", " ")[:60]
        print(f"{ts(r['ZLASTMESSAGEDATE'])}  {name}{unread}\n    {last}")


def find_chat(con, term):
    like = f"%{term}%"
    rows = con.execute(
        "SELECT Z_PK, ZPARTNERNAME, ZCONTACTJID FROM ZWACHATSESSION "
        "WHERE ZPARTNERNAME LIKE ? OR ZCONTACTJID LIKE ? "
        "ORDER BY ZLASTMESSAGEDATE DESC", (like, like)).fetchall()
    if not rows:
        sys.exit(f"No chat matches '{term}'")
    if len(rows) > 1:
        print(f"Multiple matches, using first: " +
              "; ".join(r["ZPARTNERNAME"] or r["ZCONTACTJID"] for r in rows[:5]),
              file=sys.stderr)
    return rows[0]


def cmd_read(con, a):
    chat = find_chat(con, a.chat)
    q = ("SELECT m.ZMESSAGEDATE, m.ZISFROMME, g.ZMEMBERJID AS MJID, m.ZTEXT, m.ZMESSAGETYPE "
         "FROM ZWAMESSAGE m LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK=m.ZGROUPMEMBER "
         "WHERE m.ZCHATSESSION=? ")
    p = [chat["Z_PK"]]
    if a.since:
        q += "AND m.ZMESSAGEDATE>=? "
        p.append(to_apple(a.since))
    q += "ORDER BY m.ZMESSAGEDATE DESC LIMIT ?"
    p.append(a.n)
    rows = list(reversed(con.execute(q, p).fetchall()))
    name = chat["ZPARTNERNAME"] or chat["ZCONTACTJID"]
    if a.json:
        return print(json.dumps([{"time": ts(r["ZMESSAGEDATE"]),
                                  "from": sender(r, name),
                                  "text": body(r)} for r in rows], indent=2))
    print(f"=== {name} ===")
    for r in rows:
        who = sender(r, name)
        print(f"[{ts(r['ZMESSAGEDATE'])}] {who}: {body(r)}")


def cmd_search(con, a):
    q = ("SELECT m.ZMESSAGEDATE, m.ZISFROMME, m.ZTEXT, m.ZMESSAGETYPE, g.ZMEMBERJID AS MJID, "
         "c.ZPARTNERNAME, c.ZCONTACTJID FROM ZWAMESSAGE m "
         "JOIN ZWACHATSESSION c ON c.Z_PK=m.ZCHATSESSION "
         "LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK=m.ZGROUPMEMBER WHERE m.ZTEXT LIKE ? ")
    p = [f"%{a.text}%"]
    if a.chat:
        q += "AND (c.ZPARTNERNAME LIKE ? OR c.ZCONTACTJID LIKE ?) "
        p += [f"%{a.chat}%"] * 2
    q += "ORDER BY m.ZMESSAGEDATE DESC LIMIT ?"
    p.append(a.n)
    rows = con.execute(q, p).fetchall()
    for r in rows:
        chat = r["ZPARTNERNAME"] or r["ZCONTACTJID"]
        who = sender(r, chat)
        print(f"[{ts(r['ZMESSAGEDATE'])}] {chat} | {who}: {body(r)}")


def cmd_watch(_, a):
    # Each poll takes a fresh snapshot (the DB is copied, never opened live), so
    # keep the interval modest: the copy is ~100MB+.
    def poll(last):
        con = snapshot()
        try:
            if last is None:
                return con.execute("SELECT COALESCE(MAX(Z_PK),0) FROM ZWAMESSAGE").fetchone()[0], []
            q = ("SELECT m.Z_PK, m.ZMESSAGEDATE, m.ZISFROMME, g.ZMEMBERJID AS MJID, m.ZTEXT, "
                 "m.ZMESSAGETYPE, c.ZPARTNERNAME, c.ZCONTACTJID FROM ZWAMESSAGE m "
                 "JOIN ZWACHATSESSION c ON c.Z_PK=m.ZCHATSESSION "
                 "LEFT JOIN ZWAGROUPMEMBER g ON g.Z_PK=m.ZGROUPMEMBER WHERE m.Z_PK>? ")
            p = [last]
            if not a.mine:
                q += "AND m.ZISFROMME=0 "
            if a.chat:
                q += "AND (c.ZPARTNERNAME LIKE ? OR c.ZCONTACTJID LIKE ?) "
                p += [f"%{a.chat}%"] * 2
            q += "ORDER BY m.Z_PK"
            rows = con.execute(q, p).fetchall()
            top = con.execute("SELECT COALESCE(MAX(Z_PK),0) FROM ZWAMESSAGE").fetchone()[0]
            return max(top, last), rows
        finally:
            con.close()
            _cleanup()

    last, _rows_ = poll(None)
    print(f"Watching for new messages (every {a.interval}s, Ctrl-C to stop)...", file=sys.stderr)
    try:
        while True:
            time.sleep(a.interval)
            last, rows = poll(last)
            for r in rows:
                chat = r["ZPARTNERNAME"] or r["ZCONTACTJID"]
                who = sender(r, chat)
                if a.json:
                    print(json.dumps({"time": ts(r["ZMESSAGEDATE"]), "chat": chat,
                                      "from": who, "text": body(r)}), flush=True)
                else:
                    print(f"[{ts(r['ZMESSAGEDATE'])}] {chat} | {who}: {body(r)}", flush=True)
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("chats"); c.add_argument("-n", type=int, default=30); c.add_argument("--unread", action="store_true")
    r = sub.add_parser("read"); r.add_argument("chat"); r.add_argument("-n", type=int, default=50); r.add_argument("--since")
    s = sub.add_parser("search"); s.add_argument("text"); s.add_argument("-n", type=int, default=30); s.add_argument("--chat")
    w = sub.add_parser("watch"); w.add_argument("--chat"); w.add_argument("-i", "--interval", type=int, default=10); w.add_argument("--mine", action="store_true")
    a = ap.parse_args()
    # watch takes its own snapshot per poll
    con = None if a.cmd == "watch" else snapshot()
    {"chats": cmd_chats, "read": cmd_read, "search": cmd_search, "watch": cmd_watch}[a.cmd](con, a)


if __name__ == "__main__":
    main()
