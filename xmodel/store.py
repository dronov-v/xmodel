import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

DRAFT_FIELDS = "id,text,destination,revision,status,post_id"


@dataclass(frozen=True)
class Draft:
    id: int
    text: str
    destination: str
    revision: int
    status: str
    post_id: str | None


@dataclass(frozen=True)
class DraftPhoto:
    file_id: str
    name: str
    url: str
    marked: bool


class DraftStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.write("""
            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY,
                text TEXT NOT NULL,
                destination TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'draft',
                post_id TEXT
            )
        """)
        self.write("""
            CREATE TABLE IF NOT EXISTS draft_photos (
                draft_id INTEGER PRIMARY KEY,
                file_id TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                marked INTEGER NOT NULL DEFAULT 0,
                next_check INTEGER NOT NULL DEFAULT 0
            )
        """)
        self.write("CREATE TABLE IF NOT EXISTS administrators (id INTEGER PRIMARY KEY)")
        self.write("""
            CREATE TABLE IF NOT EXISTS draft_events (
                id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL,
                action TEXT NOT NULL, actor_id INTEGER NOT NULL, actor_name TEXT NOT NULL
            )
        """)

    def recent_events(self, draft_id):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""
                SELECT action,actor_id,actor_name FROM draft_events
                WHERE draft_id=? ORDER BY id DESC LIMIT 3
            """, (draft_id,)).fetchall()

    @staticmethod
    def record_event(db, draft_id, event):
        if event:
            db.execute("""
                INSERT INTO draft_events(draft_id,action,actor_id,actor_name) VALUES (?,?,?,?)
            """, (draft_id, *event))

    def admins(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {row[0] for row in db.execute("SELECT id FROM administrators")}

    def add_admin(self, ident):
        self.write("INSERT OR IGNORE INTO administrators VALUES (?)", ident)

    def remove_admin(self, ident):
        self.write("DELETE FROM administrators WHERE id=?", ident)

    def photo(self, draft_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT file_id,name,url,marked FROM draft_photos WHERE draft_id=?", (draft_id,)).fetchone()
        return DraftPhoto(*row) if row else None

    def photo_used(self, file_id):
        with closing(sqlite3.connect(self.path)) as db:
            return bool(db.execute("SELECT 1 FROM draft_photos WHERE file_id=?", (file_id,)).fetchone())

    def reserved_photos(self, channel):
        with closing(sqlite3.connect(self.path)) as db:
            return {row[0] for row in db.execute("""
                SELECT p.file_id FROM draft_photos AS p JOIN drafts AS d ON d.id=p.draft_id
                WHERE d.destination=? AND p.marked=0
            """, (channel,))}

    def attach_photo(self, draft, item, event=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("""
                INSERT OR IGNORE INTO draft_photos(draft_id,file_id,name,url)
                SELECT id,?,?,? FROM drafts WHERE id=? AND revision=? AND status='draft'
            """, (item["id"], item["name"], item["webContentLink"], draft.id, draft.revision)).rowcount
            if changed:
                db.execute("UPDATE drafts SET revision=revision+1 WHERE id=?", (draft.id,))
                self.record_event(db, draft.id, event)
        return bool(changed)

    def mark_photo(self, draft_id):
        self.write("UPDATE draft_photos SET marked=1 WHERE draft_id=?", draft_id)

    def remove_photo(self, draft, event=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("""
                DELETE FROM draft_photos WHERE draft_id IN (
                    SELECT id FROM drafts WHERE id=? AND revision=? AND status='draft'
                )
            """, (draft.id, draft.revision)).rowcount
            if changed:
                db.execute("UPDATE drafts SET revision=revision+1 WHERE id=?", (draft.id,))
                self.record_event(db, draft.id, event)
        return bool(changed)

    def defer_photo(self, draft_id, until):
        self.write("UPDATE draft_photos SET next_check=? WHERE draft_id=?", until, draft_id)

    def due_photos(self, now):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT d.id,d.text,d.destination,d.revision,d.status,d.post_id FROM drafts d
                JOIN draft_photos p ON p.draft_id=d.id
                WHERE d.status='submitted' AND p.marked=0 AND p.next_check<=?
                ORDER BY p.next_check LIMIT 10
            """, (now,)).fetchall()
        return [Draft(*row) for row in rows]

    def write(self, query: str, *params):
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute(query, params)
            return result.lastrowid, result.rowcount

    def create(self, text: str, destination: str) -> Draft:
        draft_id, _ = self.write(
            "INSERT INTO drafts(text, destination) VALUES (?, ?)", text, destination
        )
        return Draft(draft_id, text, destination, 1, "draft", None)

    def get(self, draft_id: int) -> Draft | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                f"SELECT {DRAFT_FIELDS} FROM drafts WHERE id = ?",
                (draft_id,),
            ).fetchone()
        return Draft(*row) if row else None

    def list(self, destination, group, offset=0):
        states = ("submitted", "sent", "error", "unknown", "sending") if group == "sent" else ("draft",)
        placeholders = ",".join("?" for _ in states)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                f"""SELECT {DRAFT_FIELDS} FROM drafts WHERE destination=?
                    AND status IN ({placeholders}) ORDER BY id DESC LIMIT 9 OFFSET ?""",
                (destination, *states, offset),
            ).fetchall()
        return [Draft(*row) for row in rows]

    def edit(self, draft: Draft, text: str, event=None) -> bool:
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
                """UPDATE drafts SET text = ?, revision = revision + 1
                   WHERE id = ? AND revision = ? AND status = 'draft' AND text != ?""",
                (text, draft.id, draft.revision, text),
            ).rowcount
            if changed:
                self.record_event(db, draft.id, event)
        return changed == 1

    def transition(
        self, draft: Draft, new_status: str, post_id: str | None = None, *, event=None
    ) -> bool:
        # A stale preview or a second tap cannot claim the same draft.
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute(
            """UPDATE drafts SET status = ?, post_id = ?
               WHERE id = ? AND revision = ? AND status = ?""",
                (new_status, post_id, draft.id, draft.revision, draft.status),
            ).rowcount
            if changed and new_status == "rejected":
                db.execute("DELETE FROM draft_photos WHERE draft_id=?", (draft.id,))
            if changed:
                self.record_event(db, draft.id, event)
        return changed == 1

