import hashlib
import json
import re
import sqlite3

from mapping import require

LINK = re.compile(r"https://t\.me/c/([1-9]\d{0,11})/([1-9]\d{0,9})(?:\?single)?")
ACTIVE = ("Queued", "Processing", "Uploading", "Link generated", "Publishing")


class Store:
    def __init__(self, path):
        self.sql = sqlite3.connect(path, timeout=30)
        self.sql.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,status TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS receipts(
            job INTEGER UNIQUE, bot TEXT, uid INTEGER, db INTEGER, ids TEXT, digest TEXT,
            UNIQUE(db,ids));
        CREATE TABLE IF NOT EXISTS events(at TEXT DEFAULT CURRENT_TIMESTAMP, job INTEGER,status TEXT,reason TEXT);
        """)
        for j in self.find("Processing", "Uploading", "Publishing"):
            if j["status"] == "Processing":
                self.save(j, "Queued")
            else:
                self.save(j, "Uncertain", "restart during " + j["status"])

    def get(self, key, default=None):
        row = self.sql.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.sql:
            self.sql.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value))
            )

    def cancel_requested_update(self):
        with self.sql:
            self.sql.execute("BEGIN IMMEDIATE")
            update = self.get("update", {})
            require(
                update.get("state") == "requested",
                "Only a waiting update can be cancelled",
            )
            self.sql.execute(
                "INSERT OR REPLACE INTO settings VALUES('update', ?)", (json.dumps({}),)
            )

    def find(self, *states):
        marks = ",".join("?" for _ in states)
        return [
            json.loads(r[0])
            for r in self.sql.execute(
                f"SELECT data FROM jobs WHERE status IN ({marks}) ORDER BY id", states
            )
        ]

    def job(self, i):
        row = self.sql.execute("SELECT data FROM jobs WHERE id=?", (i,)).fetchone()
        require(row, "unknown job")
        return json.loads(row[0])

    def save(self, j, status, reason="", *, uploaded=False):
        with self.sql:
            if not j.get("id"):
                j["id"] = self.sql.execute("INSERT INTO jobs DEFAULT VALUES").lastrowid
            if uploaded:
                self.receipt(j, record=True)
            self.sql.execute(
                "UPDATE jobs SET status=?,data=? WHERE id=?",
                (status, json.dumps(dict(j, status=status, reason=reason)), j["id"]),
            )
            self.sql.execute(
                "INSERT INTO events(job,status,reason) VALUES(?,?,?)",
                (j["id"], status, reason),
            )

        j.update(status=status, reason=reason)

    def receipt(self, j, *, record=False):
        digest = j["digest"]
        if j.get("transfer_hashes") is not None:
            digest = hashlib.sha256(
                json.dumps(
                    [digest, j["transfer_hashes"], j.get("uploaded_identity")],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        values = (
            j["id"],
            j["bot"],
            j["uid"],
            j["db"],
            json.dumps(j["uploads"]),
            digest,
        )
        if record:
            self.sql.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?)", values)
        row = self.sql.execute(
            "SELECT job,bot,uid,db,ids,digest FROM receipts WHERE job=?", (j["id"],)
        ).fetchone()
        require(row == values, "upload receipt mismatch")

    def check_recovery(self, j, ids, dates):
        events = self.sql.execute(
            """SELECT status, CAST(strftime('%s', at) AS INTEGER) FROM events
               WHERE job=? AND status IN ('Uploading','Uncertain')
               ORDER BY rowid DESC LIMIT 2""",
            (j["id"],),
        ).fetchall()
        require(
            len(events) == 2 and [row[0] for row in events] == ["Uncertain", "Uploading"]
            and all(date is not None and events[1][1] <= date <= events[0][1] for date in dates),
            "DB messages are outside this job's upload window",
        )
        used = self.sql.execute(
            "SELECT ids FROM receipts WHERE db=?", (j["db"],)
        )
        require(
            not any(set(ids).intersection(json.loads(row[0])) for row in used),
            "DB messages already belong to an upload receipt",
        )

    def enqueue(
        self,
        links,
        config,
        *,
        max_links=50,
        bot_override=None,
        dest_override=None,
    ):
        require(config.sources, "set /source or send a valid link first")
        bot = (
            bot_override.strip().lstrip("@").lower()
            if bot_override
            else self.get("selected")
        )
        require(bot in self.get("bots", {}), "use /filebot use first")
        bot_dests = (self.get("bot_dests") or {}).get(bot) or []
        dest = (
            dest_override
            if dest_override is not None
            else (bot_dests[0] if bot_dests else config.dest)
        )
        require(dest is not None, "set /destination or /route bot destination first")
        uid, db = self.get("bots")[bot]
        require(config.bindings.get(bot) == [uid, db], "binding changed")
        require(1 <= len(links) <= max_links, f"send 1–{max_links} links")
        posts = []
        for url in links:
            match = LINK.fullmatch(url)
            require(match, "expected https://t.me/c/1234567890/42")
            channel, mid = map(int, match.groups())
            src = -1000000000000 - channel
            require(
                src in config.sources and mid < 2**31,
                "source or message not authorized",
            )
            posts.append((src, mid))
        result = []
        batch_id = None
        if len(posts) > 1:
            import uuid

            batch_id = uuid.uuid4().hex
        for src, mid in posts:
            j = {
                "src": src,
                "mid": mid,
                "members": [mid],
                "bot": bot,
                "uid": uid,
                "db": db,
                "dest": dest,
                "position": config.position,
                "uploads": [],
                "published": [],
                "token": None,
                "link": None,
            }
            if batch_id:
                j["batch_id"] = batch_id
            self.save(j, "Queued")
            result.append(f"#{j['id']}")
        if len(result) > 20:
            return f"Queued {len(result)} jobs ({result[0]}–{result[-1]})"
        return " ".join(result)

    def batch_stats(self, batch_id):
        rows = [
            json.loads(r[0])
            for r in self.sql.execute(
                "SELECT data FROM jobs WHERE json_extract(data, '$.batch_id')=? ORDER BY id",
                (batch_id,),
            )
        ]
        published = sum(1 for j in rows if j["status"] == "Published")
        failed_ids = [j["id"] for j in rows if j["status"] == "Failed"]
        uncertain_ids = [j["id"] for j in rows if j["status"] == "Uncertain"]
        skipped = sum(
            1
            for j in rows
            if j["status"] == "Cancelled" and j.get("reason") == "skipped album item"
        )
        cancelled = sum(
            1
            for j in rows
            if j["status"] == "Cancelled" and j.get("reason") != "skipped album item"
        )
        active = sum(1 for j in rows if j["status"] in ACTIVE)
        return {
            "batch_id": batch_id,
            "total": len(rows),
            "published": published,
            "failed": len(failed_ids),
            "skipped": skipped,
            "cancelled": cancelled,
            "uncertain": len(uncertain_ids),
            "active": active,
            "done": published + len(failed_ids) + skipped + cancelled + len(uncertain_ids),
            "failed_ids": failed_ids,
            "uncertain_ids": uncertain_ids,
            "first_id": rows[0]["id"] if rows else 0,
            "last_id": rows[-1]["id"] if rows else 0,
        }

    def retry_failed(self):
        failed = self.find("Failed")
        for j in failed:
            j["approved"] = False
            j.pop("bot_source", None)
            j.pop("auto_retries", None)
            self.save(j, "Queued")
        return len(failed)


def expand_batch_links(first_url, last_url, *, max_count=500):
    """Expand two private channel post links from the same channel into an inclusive range of URLs."""
    m1 = LINK.fullmatch(first_url.strip())
    m2 = LINK.fullmatch(last_url.strip())
    require(
        m1 and m2,
        "Use /batch https://t.me/c/1234567890/10 https://t.me/c/1234567890/50",
    )
    ch1, id1 = map(int, m1.groups())
    ch2, id2 = map(int, m2.groups())
    require(ch1 == ch2, "Both batch links must be from the same channel")
    start, end = (id1, id2) if id1 <= id2 else (id2, id1)
    count = end - start + 1
    require(
        1 <= count <= max_count,
        f"Batch range is {count} posts; max {max_count} supported per /batch",
    )
    return [f"https://t.me/c/{ch1}/{mid}" for mid in range(start, end + 1)]
