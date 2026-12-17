"""Today's box-sticker list, shared by everyone who prints stickers.

The stickers page used to keep its queue in each browser, so two people at two
PCs each saw only their own consignments. This is the one list they share: who
added each row, and whether it has been printed yet.

It is deliberately NOT part of the gate pass book. A sticker is still not a
record (see app.print_stickers): it goes on a box and is thrown away with it.
So the list lives in its own small file beside the book, storage/
sticker_queue.db, and holds one day only. Every read and write first deletes
anything from before today, so at midnight the list empties itself, and with
secure_delete the old rows are overwritten in the file rather than left in
its free pages. Nothing about yesterday's stickers is kept.

Nothing here touches gate_pass.db, its schema or its SCHEMA_VERSION.
"""

import re
import sqlite3
from datetime import datetime
from pathlib import Path

import db

FILE_NAME = "sticker_queue.db"

# The browser builds every card of a print, so one job is capped where the page
# caps it (app.MAX_STICKERS is passed in, to keep a single source).
MAX_TEXT = 80          # a sender or receiver longer than this does not fit a label
MAX_LR = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,                 -- YYYY-MM-DD, office clock
    lr TEXT NOT NULL,
    sender TEXT NOT NULL,
    receiver TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    added_by TEXT NOT NULL,            -- display name, snapshotted
    added_at TEXT NOT NULL,
    printed_at TEXT,                   -- NULL until somebody prints it
    printed_by TEXT,
    UNIQUE (day, lr)
);
"""


class QueueError(ValueError):
    """Something the person printing can fix; the message says what."""


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=db.BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    db._apply_pragmas(conn)
    # Deleted rows are overwritten in the file, not left in its free pages.
    conn.execute("PRAGMA secure_delete = ON")
    conn.executescript(SCHEMA)
    return conn


def _clock(now):
    return now or datetime.now(db.IST)


def _sweep(conn, now):
    """Drop every row from before today. Run at the top of every call."""
    conn.execute("DELETE FROM jobs WHERE day <> ?", (_clock(now).strftime("%Y-%m-%d"),))


def jobs(conn, now=None):
    """Today's list, oldest first, as plain dicts for the page."""
    _sweep(conn, now)
    today = _clock(now).strftime("%Y-%m-%d")
    return [dict(row) for row in conn.execute(
        "SELECT id, lr, sender, receiver, qty, added_by, added_at, printed_at, printed_by "
        "FROM jobs WHERE day = ? ORDER BY id", (today,))]


def _clean(lr, sender, receiver, qty, max_qty):
    lr = str(lr or "").strip()
    sender = " ".join(str(sender or "").split())
    receiver = " ".join(str(receiver or "").split())
    missing = [name for name, value in (("LR Number", lr), ("Sender", sender),
                                        ("Receiver", receiver)) if not value]
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        qty = 0
    if qty < 1:
        missing.append("Number of Boxes")
    if missing:
        raise QueueError("Please fill in " + ", ".join(missing) + ".")
    if not re.fullmatch(r"\d+", lr):
        raise QueueError(f'LR Number can contain digits only. "{lr}" has other characters in it.')
    if len(lr) > MAX_LR:
        raise QueueError(f"LR Number can be at most {MAX_LR} digits.")
    if len(sender) > MAX_TEXT or len(receiver) > MAX_TEXT:
        raise QueueError(f"Sender and Receiver can be at most {MAX_TEXT} characters.")
    return lr, sender, receiver, min(qty, max_qty)


def _duplicate(conn, lr, today, except_id=None):
    row = conn.execute("SELECT id, added_by FROM jobs WHERE day = ? AND lr = ? AND id IS NOT ?",
                       (today, lr, except_id)).fetchone()
    if row:
        raise QueueError(f'Duplicate LR Number. "{lr}" is already in today\'s list '
                         f"(added by {row['added_by']}). Duplicate entries are not allowed.")


def add(conn, lr, sender, receiver, qty, added_by, max_qty, now=None):
    lr, sender, receiver, qty = _clean(lr, sender, receiver, qty, max_qty)
    moment = _clock(now)
    today = moment.strftime("%Y-%m-%d")
    with db.writing(conn):
        _sweep(conn, now)
        _duplicate(conn, lr, today)
        conn.execute(
            "INSERT INTO jobs (day, lr, sender, receiver, qty, added_by, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (today, lr, sender, receiver, qty, added_by,
             moment.strftime(db.TIMESTAMP_FORMAT)))


def update(conn, job_id, lr, sender, receiver, qty, max_qty, now=None):
    """Correct a row. Who added it and whether it was printed stay as they were."""
    lr, sender, receiver, qty = _clean(lr, sender, receiver, qty, max_qty)
    today = _clock(now).strftime("%Y-%m-%d")
    with db.writing(conn):
        _sweep(conn, now)
        if not conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
            raise QueueError("That row is no longer in the list — somebody may have removed it.")
        _duplicate(conn, lr, today, except_id=job_id)
        conn.execute("UPDATE jobs SET lr = ?, sender = ?, receiver = ?, qty = ? WHERE id = ?",
                     (lr, sender, receiver, qty, job_id))


def remove(conn, job_id, now=None):
    with db.writing(conn):
        _sweep(conn, now)
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def clear(conn):
    conn.execute("DELETE FROM jobs")


def mark_printed(conn, job_ids, printed_by, now=None):
    """Printed rows lose their highlight. A reprint keeps the first print's stamp."""
    moment = _clock(now)
    ids = [int(i) for i in job_ids]
    if not ids:
        return
    with db.writing(conn):
        _sweep(conn, now)
        conn.executemany(
            "UPDATE jobs SET printed_at = ?, printed_by = ? WHERE id = ? AND printed_at IS NULL",
            [(moment.strftime(db.TIMESTAMP_FORMAT), printed_by, i) for i in ids])
