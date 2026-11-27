"""SQLite camera state for the local browser webcam, using the hosted capture workflow."""
import json
import time

from .database import canonical_json
from .serverless_box import ServerlessBox


class LocalWebcamBox(ServerlessBox):
    def initialize(self):
        with self.database.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS local_webcam_state (
                id INTEGER PRIMARY KEY CHECK (id = 1), snapshot TEXT NOT NULL,
                token TEXT, expires REAL NOT NULL DEFAULT 0)""")
            db.execute("INSERT OR IGNORE INTO local_webcam_state(id, snapshot) VALUES (1, '{}')")
            db.commit()

    def read_snapshot(self, preview):
        with self.database.connect() as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM local_webcam_state WHERE id = 1").fetchone()[0])
        if not preview:
            snapshot.pop("preview", None)
        return snapshot

    def claim_snapshot(self, token):
        now = time.time()
        with self.database.connect() as db:
            row = db.execute("""UPDATE local_webcam_state SET token = ?, expires = ?
                WHERE id = 1 AND (token IS NULL OR expires <= ?) RETURNING snapshot""",
                (token, now + 120, now)).fetchone()
            db.commit()
        return json.loads(row[0]) if row else None

    def save_snapshot(self, token, snapshot, release):
        with self.database.connect() as db:
            changed = db.execute("""UPDATE local_webcam_state SET snapshot = ?, token = ?, expires = ?
                WHERE id = 1 AND token = ?""",
                (canonical_json(snapshot), None if release else token, 0 if release else time.time() + 120, token)).rowcount
            db.commit()
        return changed == 1
