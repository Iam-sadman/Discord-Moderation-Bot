"""
Forms and Dynamic Survey Management Database Service.
Manages persistent storage in data/forms.db with SQLite WAL mode,
transaction safety, indexing, and connection pooling.
"""

import os
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Tuple
import aiosqlite

logger = logging.getLogger("FormsDB")

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "forms.db")


def normalize_unique_value(val: Any) -> str:
    """Normalizes a field answer for case- and whitespace-insensitive uniqueness checks."""
    if val is None:
        return ""
    return " ".join(str(val).strip().split()).casefold()


class FormsDB:
    _instance: Optional["FormsDB"] = None

    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._initialized = False

    @classmethod
    def get_instance(cls, db_path: Optional[str] = None) -> "FormsDB":
        if cls._instance is None:
            cls._instance = cls(db_path or DB_PATH)
        return cls._instance

    @asynccontextmanager
    async def get_connection(self):
        """Yields a configured connection with WAL mode, busy timeout, and foreign keys."""
        async with aiosqlite.connect(self.db_path, timeout=30.0) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            yield conn

    async def init_db(self):
        """Initializes tables, indices, and integrity constraints."""
        if self._initialized:
            return

        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        async with self.get_connection() as db:
            # 1. Forms master table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS forms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    panel_channel_id INTEGER,
                    panel_message_id INTEGER,
                    dest_channel_id INTEGER NOT NULL,
                    review_enabled BOOLEAN DEFAULT 0,
                    approved_role_id INTEGER,
                    is_enabled BOOLEAN DEFAULT 1,
                    opens_at INTEGER,
                    closes_at INTEGER,
                    is_closed BOOLEAN DEFAULT 0,
                    max_submissions_per_user INTEGER DEFAULT 0,
                    cooldown_seconds INTEGER DEFAULT 60,
                    allow_edit BOOLEAN DEFAULT 1,
                    created_by TEXT NOT NULL,
                    closed_report_sent BOOLEAN DEFAULT 0,
                    open_panel_synced BOOLEAN DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            for alter_sql in (
                "ALTER TABLE forms ADD COLUMN open_panel_synced BOOLEAN DEFAULT 0;",
                "ALTER TABLE forms ADD COLUMN allow_edit BOOLEAN DEFAULT 1;",
            ):
                try:
                    await db.execute(alter_sql)
                except Exception:
                    pass
            await db.execute("CREATE INDEX IF NOT EXISTS idx_forms_guild ON forms(guild_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_forms_panel_msg ON forms(panel_message_id);")

            # 2. Form custom questions table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS form_questions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    form_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    style TEXT DEFAULT 'short',
                    placeholder TEXT,
                    required BOOLEAN DEFAULT 1,
                    min_length INTEGER DEFAULT 0,
                    max_length INTEGER DEFAULT 1000,
                    is_unique BOOLEAN DEFAULT 0,
                    position INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(form_id) REFERENCES forms(id) ON DELETE CASCADE
                );
            """)
            try:
                await db.execute("ALTER TABLE form_questions ADD COLUMN is_unique BOOLEAN DEFAULT 0;")
            except Exception:
                pass
            await db.execute("CREATE INDEX IF NOT EXISTS idx_form_questions_form ON form_questions(form_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_form_questions_pos ON form_questions(form_id, position);")

            # 3. Form submissions table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS form_submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    form_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    user_discriminator TEXT DEFAULT '0',
                    user_avatar_url TEXT,
                    status TEXT DEFAULT 'submitted',
                    answers_json TEXT NOT NULL,
                    dest_message_id INTEGER,
                    reviewer_id INTEGER,
                    reviewer_name TEXT,
                    review_note TEXT,
                    reviewed_at TIMESTAMP,
                    edit_count INTEGER DEFAULT 0,
                    edited_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(form_id) REFERENCES forms(id) ON DELETE CASCADE
                );
            """)
            for alter_sql in (
                "ALTER TABLE form_submissions ADD COLUMN edit_count INTEGER DEFAULT 0;",
                "ALTER TABLE form_submissions ADD COLUMN edited_at TIMESTAMP;",
            ):
                try:
                    await db.execute(alter_sql)
                except Exception:
                    pass
            await db.execute("CREATE INDEX IF NOT EXISTS idx_form_subs_form ON form_submissions(form_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_form_subs_guild_user ON form_submissions(guild_id, user_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_form_subs_dest_msg ON form_submissions(dest_message_id);")

            # 4. Atomic unique field value index table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS form_unique_values (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    form_id INTEGER NOT NULL,
                    question_id INTEGER NOT NULL,
                    submission_id INTEGER NOT NULL,
                    normalized_value TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(form_id, question_id, normalized_value),
                    FOREIGN KEY(form_id) REFERENCES forms(id) ON DELETE CASCADE,
                    FOREIGN KEY(question_id) REFERENCES form_questions(id) ON DELETE CASCADE,
                    FOREIGN KEY(submission_id) REFERENCES form_submissions(id) ON DELETE CASCADE
                );
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_form_unique_lookup ON form_unique_values(form_id, question_id, normalized_value);"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_form_unique_sub ON form_unique_values(submission_id);"
            )

            # 5. Submission edit audit log table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS form_submission_edits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    submission_id INTEGER NOT NULL,
                    form_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    editor_id INTEGER NOT NULL,
                    old_answers_json TEXT NOT NULL,
                    new_answers_json TEXT NOT NULL,
                    changed_fields_json TEXT NOT NULL,
                    edited_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(submission_id) REFERENCES form_submissions(id) ON DELETE CASCADE,
                    FOREIGN KEY(form_id) REFERENCES forms(id) ON DELETE CASCADE
                );
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_form_sub_edits_sub ON form_submission_edits(submission_id, id DESC);"
            )

            # Ensure existing unique questions are indexed for non-rejected submissions
            cur_uq = await db.execute("SELECT id, form_id FROM form_questions WHERE is_unique = 1")
            uq_rows = await cur_uq.fetchall()
            for uq in uq_rows:
                await self._sync_unique_index_for_question(db, uq["form_id"], uq["id"])

            await db.commit()

        self._initialized = True
        logger.info("FormsDB initialized successfully at %s", self.db_path)

    async def _sync_unique_index_for_question(self, db: aiosqlite.Connection, form_id: int, question_id: int) -> None:
        """Backfills form_unique_values for a question marked unique from non-rejected submissions."""
        cur = await db.execute(
            "SELECT id, answers_json FROM form_submissions WHERE form_id = ? AND status != 'rejected' ORDER BY id ASC",
            (form_id,)
        )
        rows = await cur.fetchall()
        for row in rows:
            try:
                ans_dict = json.loads(row["answers_json"] or "{}")
            except Exception:
                continue
            raw_val = ans_dict.get(str(question_id))
            if raw_val is None:
                raw_val = ans_dict.get(question_id)
            norm = normalize_unique_value(raw_val)
            if norm:
                await db.execute(
                    "INSERT OR IGNORE INTO form_unique_values (form_id, question_id, submission_id, normalized_value) VALUES (?, ?, ?, ?)",
                    (form_id, question_id, row["id"], norm)
                )

    async def _collect_unique_conflicts(
        self,
        db: aiosqlite.Connection,
        form_id: int,
        unique_questions: List[Dict[str, Any]],
        answers: Dict[str, Any],
        exclude_sub_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Returns any unique-question values in `answers` that conflict with another active submission."""
        conflicts: List[Dict[str, Any]] = []
        for q in unique_questions:
            qid = q["id"]
            raw_val = answers.get(str(qid))
            if raw_val is None:
                raw_val = answers.get(qid)
            norm = normalize_unique_value(raw_val)
            if not norm:
                continue

            if exclude_sub_id is not None:
                cur = await db.execute(
                    "SELECT submission_id FROM form_unique_values WHERE form_id = ? AND question_id = ? AND normalized_value = ? AND submission_id != ? LIMIT 1",
                    (form_id, qid, norm, exclude_sub_id)
                )
            else:
                cur = await db.execute(
                    "SELECT submission_id FROM form_unique_values WHERE form_id = ? AND question_id = ? AND normalized_value = ? LIMIT 1",
                    (form_id, qid, norm)
                )
            existing = await cur.fetchone()
            if existing:
                conflicts.append({
                    "question_id": qid,
                    "label": q.get("label", f"Question #{qid}"),
                    "value": str(raw_val).strip(),
                    "normalized_value": norm,
                    "existing_submission_id": existing[0],
                })
        return conflicts

    async def _insert_unique_values_for_submission(
        self,
        db: aiosqlite.Connection,
        form_id: int,
        sub_id: int,
        unique_questions: List[Dict[str, Any]],
        answers: Dict[str, Any],
        ignore_conflicts: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Inserts normalized unique-field rows for a submission; returns first conflict dict on IntegrityError."""
        verb = "INSERT OR IGNORE" if ignore_conflicts else "INSERT"
        for q in unique_questions:
            qid = q["id"]
            raw_val = answers.get(str(qid))
            if raw_val is None:
                raw_val = answers.get(qid)
            norm = normalize_unique_value(raw_val)
            if not norm:
                continue
            try:
                await db.execute(
                    f"{verb} INTO form_unique_values (form_id, question_id, submission_id, normalized_value) VALUES (?, ?, ?, ?)",
                    (form_id, qid, sub_id, norm)
                )
            except aiosqlite.IntegrityError:
                return {
                    "question_id": qid,
                    "label": q.get("label", f"Question #{qid}"),
                    "value": str(raw_val).strip(),
                    "normalized_value": norm,
                }
        return None

    # =========================================================================
    # Forms CRUD Operations
    # =========================================================================

    async def create_form(
        self,
        guild_id: int,
        title: str,
        dest_channel_id: int,
        description: Optional[str] = None,
        panel_channel_id: Optional[int] = None,
        review_enabled: bool = False,
        approved_role_id: Optional[int] = None,
        is_enabled: bool = True,
        opens_at: Optional[int] = None,
        closes_at: Optional[int] = None,
        max_submissions_per_user: int = 0,
        cooldown_seconds: int = 60,
        allow_edit: bool = True,
        created_by: str = "System"
    ) -> int:
        """Creates a new form and returns its generated form ID."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                INSERT INTO forms (
                    guild_id, title, description, panel_channel_id, dest_channel_id,
                    review_enabled, approved_role_id, is_enabled, opens_at, closes_at,
                    max_submissions_per_user, cooldown_seconds, allow_edit, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                guild_id, title.strip(), description.strip() if description else None,
                panel_channel_id, dest_channel_id, 1 if review_enabled else 0,
                approved_role_id, 1 if is_enabled else 0, opens_at, closes_at,
                max(0, max_submissions_per_user), max(0, cooldown_seconds),
                1 if allow_edit else 0, created_by
            ))
            await db.commit()
            return cursor.lastrowid

    async def get_form(self, guild_id: int, form_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a single form enforcing strict guild scoping (Anti-IDOR)."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT * FROM forms WHERE id = ? AND guild_id = ?",
                (form_id, guild_id)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return dict(row)

    async def get_form_any(self, form_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a form by ID without guild scoping (used by global DynamicItem callbacks)."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("SELECT * FROM forms WHERE id = ?", (form_id,))
            row = await cursor.fetchone()
            if not row:
                return None
            return dict(row)

    async def get_form_by_panel_message(self, message_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a form matching a published Discord panel message ID."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("SELECT * FROM forms WHERE panel_message_id = ?", (message_id,))
            row = await cursor.fetchone()
            if not row:
                return None
            return dict(row)

    async def list_forms(self, guild_id: int) -> List[Dict[str, Any]]:
        """Lists all forms for a guild along with question counts and submission stats."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT 
                    f.*,
                    (SELECT COUNT(*) FROM form_questions q WHERE q.form_id = f.id) AS question_count,
                    (SELECT COUNT(*) FROM form_submissions s WHERE s.form_id = f.id) AS total_submissions,
                    (SELECT COUNT(*) FROM form_submissions s WHERE s.form_id = f.id AND s.status = 'pending') AS pending_submissions,
                    (SELECT COUNT(*) FROM form_submissions s WHERE s.form_id = f.id AND s.status = 'approved') AS approved_submissions,
                    (SELECT COUNT(*) FROM form_submissions s WHERE s.form_id = f.id AND s.status = 'rejected') AS rejected_submissions
                FROM forms f
                WHERE f.guild_id = ?
                ORDER BY f.id DESC
            """, (guild_id,))
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def update_form(self, guild_id: int, form_id: int, **fields) -> bool:
        """Updates specific fields of a form under strict guild scoping."""
        await self.init_db()
        allowed_keys = {
            "title", "description", "panel_channel_id", "panel_message_id",
            "dest_channel_id", "review_enabled", "approved_role_id", "is_enabled",
            "opens_at", "closes_at", "is_closed", "max_submissions_per_user",
            "cooldown_seconds", "allow_edit", "closed_report_sent", "open_panel_synced"
        }
        updates = []
        params = []
        for key, val in fields.items():
            if key in allowed_keys:
                updates.append(f"{key} = ?")
                if isinstance(val, bool):
                    params.append(1 if val else 0)
                else:
                    params.append(val)

        # When opens_at is updated and open_panel_synced isn't explicitly set, reset open_panel_synced to 0
        if "opens_at" in fields and "open_panel_synced" not in fields:
            updates.append("open_panel_synced = 0")

        # When reopening a form and closed_report_sent isn't explicitly set, reset closed_report_sent to 0
        if fields.get("is_closed") is False and "closed_report_sent" not in fields:
            updates.append("closed_report_sent = 0")

        if not updates:
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([form_id, guild_id])

        sql = f"UPDATE forms SET {', '.join(updates)} WHERE id = ? AND guild_id = ?"
        async with self.get_connection() as db:
            cursor = await db.execute(sql, params)
            await db.commit()
            return cursor.rowcount > 0

    async def delete_form(self, guild_id: int, form_id: int) -> bool:
        """Deletes a form and cascades all its questions and submissions."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("DELETE FROM forms WHERE id = ? AND guild_id = ?", (form_id, guild_id))
            await db.commit()
            return cursor.rowcount > 0

    async def update_panel_message(self, form_id: int, channel_id: int, message_id: int) -> bool:
        """Stores published Discord channel and message IDs for a form."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE forms SET panel_channel_id = ?, panel_message_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (channel_id, message_id, form_id)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def set_form_closed(self, guild_id: int, form_id: int, is_closed: bool) -> bool:
        """Manually toggles the closed status of a form."""
        return await self.update_form(guild_id, form_id, is_closed=is_closed)

    async def mark_closed_report_sent(self, form_id: int) -> bool:
        """Marks that the automated expiration CSV report has been delivered."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE forms SET closed_report_sent = 1 WHERE id = ?",
                (form_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def mark_open_panel_synced(self, form_id: int) -> bool:
        """Marks that the transition from Scheduled -> Open has been synced to the Discord panel."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE forms SET open_panel_synced = 1 WHERE id = ?",
                (form_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_due_open_forms(self, current_time: int) -> List[Dict[str, Any]]:
        """Finds unsynced forms scheduled to open whose opens_at <= current_time < closes_at."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT * FROM forms 
                WHERE is_enabled = 1 
                  AND is_closed = 0
                  AND opens_at IS NOT NULL 
                  AND opens_at <= ? 
                  AND (closes_at IS NULL OR closes_at > ?)
                  AND panel_message_id IS NOT NULL
                  AND (open_panel_synced IS NULL OR open_panel_synced = 0)
            """, (current_time, current_time))
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_due_close_forms(self, current_time: int) -> List[Dict[str, Any]]:
        """Finds active forms whose closes_at <= current_time but have not yet been marked closed."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT * FROM forms 
                WHERE is_enabled = 1 
                  AND is_closed = 0
                  AND closes_at IS NOT NULL 
                  AND closes_at <= ?
            """, (current_time,))
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # =========================================================================
    # Questions CRUD Operations
    # =========================================================================

    async def add_question(
        self,
        form_id: int,
        label: str,
        style: str = "short",
        placeholder: Optional[str] = None,
        required: bool = True,
        min_length: int = 0,
        max_length: int = 1000,
        position: Optional[int] = None,
        is_unique: bool = False,
    ) -> int:
        """Adds a question to a form. Automatically determines next position if unset."""
        await self.init_db()
        # Cap limits to ensure Discord embed safety (max_length <= 1000)
        safe_min = max(0, min(min_length, 1000))
        safe_max = max(1, min(max_length, 1000))
        if safe_min > safe_max:
            safe_min = safe_max

        safe_label = label.strip()[:45]
        safe_placeholder = (placeholder.strip()[:100]) if placeholder else None
        safe_style = "paragraph" if style.lower() in ("paragraph", "long", "textarea") else "short"

        async with self.get_connection() as db:
            if position is None:
                cursor = await db.execute(
                    "SELECT COALESCE(MAX(position), 0) + 1 FROM form_questions WHERE form_id = ?",
                    (form_id,)
                )
                pos_row = await cursor.fetchone()
                target_pos = pos_row[0] if pos_row else 1
            else:
                target_pos = max(1, position)

            cursor = await db.execute("""
                INSERT INTO form_questions (
                    form_id, label, style, placeholder, required, min_length, max_length, is_unique, position
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                form_id, safe_label, safe_style, safe_placeholder,
                1 if required else 0, safe_min, safe_max, 1 if is_unique else 0, target_pos
            ))
            await db.commit()
            return cursor.lastrowid

    async def get_questions(self, form_id: int) -> List[Dict[str, Any]]:
        """Retrieves all questions for a form ordered by position."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT * FROM form_questions WHERE form_id = ? ORDER BY position ASC, id ASC",
                (form_id,)
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_question(self, form_id: int, question_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a single question scoped by form_id."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT * FROM form_questions WHERE id = ? AND form_id = ?",
                (question_id, form_id)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return dict(row)

    async def update_question(self, form_id: int, question_id: int, **fields) -> bool:
        """Updates a question's attributes."""
        await self.init_db()
        allowed = {"label", "style", "placeholder", "required", "min_length", "max_length", "position", "is_unique"}
        updates = []
        params = []
        for key, val in fields.items():
            if key in allowed:
                if key == "label" and val:
                    val = str(val).strip()[:45]
                elif key == "placeholder" and val:
                    val = str(val).strip()[:100]
                elif key == "style" and val:
                    val = "paragraph" if str(val).lower() in ("paragraph", "long", "textarea") else "short"
                elif key in ("required", "is_unique"):
                    val = 1 if val else 0
                elif key in ("min_length", "max_length"):
                    val = max(0, min(int(val if val is not None else 0), 1000))
                elif key == "position":
                    val = max(1, int(val if val is not None else 1))

                updates.append(f"{key} = ?")
                params.append(val)

        if not updates:
            return False

        params.extend([question_id, form_id])
        sql = f"UPDATE form_questions SET {', '.join(updates)} WHERE id = ? AND form_id = ?"
        async with self.get_connection() as db:
            cursor = await db.execute(sql, params)
            updated = cursor.rowcount > 0
            if updated and "is_unique" in fields:
                if fields["is_unique"]:
                    await self._sync_unique_index_for_question(db, form_id, question_id)
                else:
                    await db.execute(
                        "DELETE FROM form_unique_values WHERE form_id = ? AND question_id = ?",
                        (form_id, question_id)
                    )
            await db.commit()
            return updated

    async def delete_question(self, form_id: int, question_id: int) -> bool:
        """Deletes a question and adjusts remaining question positions."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM form_questions WHERE id = ? AND form_id = ?",
                (question_id, form_id)
            )
            deleted = cursor.rowcount > 0
            if deleted:
                # Re-normalize positions: 1, 2, 3...
                cur = await db.execute(
                    "SELECT id FROM form_questions WHERE form_id = ? ORDER BY position ASC, id ASC",
                    (form_id,)
                )
                rows = await cur.fetchall()
                for idx, r in enumerate(rows, start=1):
                    await db.execute("UPDATE form_questions SET position = ? WHERE id = ?", (idx, r[0]))
                await db.commit()
            return deleted

    async def reorder_questions(self, form_id: int, question_ids: List[int]) -> bool:
        """Updates question order based on an ordered list of question IDs."""
        await self.init_db()
        async with self.get_connection() as db:
            for position, qid in enumerate(question_ids, start=1):
                await db.execute(
                    "UPDATE form_questions SET position = ? WHERE id = ? AND form_id = ?",
                    (position, qid, form_id)
                )
            await db.commit()
            return True

    # =========================================================================
    # Submissions CRUD Operations
    # =========================================================================

    async def find_duplicate_unique_fields(
        self,
        form_id: int,
        questions: List[Dict[str, Any]],
        answers: Dict[str, Any],
        exclude_sub_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Checks a subset (or all) of questions marked unique for duplicate values against existing submissions."""
        unique_qs = [q for q in questions if q.get("is_unique")]
        if not unique_qs:
            return []
        await self.init_db()
        async with self.get_connection() as db:
            return await self._collect_unique_conflicts(db, form_id, unique_qs, answers, exclude_sub_id=exclude_sub_id)

    async def create_submission_atomic(
        self,
        form_id: int,
        guild_id: int,
        user_id: int,
        user_name: str,
        user_discriminator: str,
        user_avatar_url: Optional[str],
        answers: Dict[str, Any],
        status: str = "submitted",
        dest_message_id: Optional[int] = None,
    ) -> Tuple[Optional[int], List[Dict[str, Any]]]:
        """
        Atomically validates unique fields and creates a new submission inside a SQLite BEGIN IMMEDIATE transaction.
        Returns (sub_id, []) on success, or (None, conflicts) if any unique field collides.
        """
        await self.init_db()
        answers_str = json.dumps(answers, ensure_ascii=False)
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur_q = await db.execute(
                    "SELECT id, label FROM form_questions WHERE form_id = ? AND is_unique = 1 ORDER BY position ASC, id ASC",
                    (form_id,)
                )
                unique_qs = [dict(r) for r in await cur_q.fetchall()]
                conflicts = await self._collect_unique_conflicts(db, form_id, unique_qs, answers)
                if conflicts:
                    await db.rollback()
                    return None, conflicts

                cursor = await db.execute("""
                    INSERT INTO form_submissions (
                        form_id, guild_id, user_id, user_name, user_discriminator,
                        user_avatar_url, status, answers_json, dest_message_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    form_id, guild_id, user_id, user_name, user_discriminator,
                    user_avatar_url, status, answers_str, dest_message_id
                ))
                sub_id = cursor.lastrowid

                if status != "rejected" and unique_qs:
                    conflict = await self._insert_unique_values_for_submission(db, form_id, sub_id, unique_qs, answers)
                    if conflict:
                        await db.rollback()
                        return None, [conflict]

                await db.commit()
                return sub_id, []
            except Exception:
                await db.rollback()
                raise

    async def get_submission_edits(self, sub_id: int, guild_id: int) -> List[Dict[str, Any]]:
        """Returns the chronological edit audit log (newest first) for a submission."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT id, submission_id, form_id, guild_id, editor_id,
                       old_answers_json, new_answers_json, changed_fields_json, edited_at
                FROM form_submission_edits
                WHERE submission_id = ? AND guild_id = ?
                ORDER BY id DESC
            """, (sub_id, guild_id))
            rows = await cursor.fetchall()
            edits: List[Dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                try:
                    item["changed_fields"] = json.loads(item.get("changed_fields_json") or "[]")
                except Exception:
                    item["changed_fields"] = []
                try:
                    item["old_answers"] = json.loads(item.get("old_answers_json") or "{}")
                except Exception:
                    item["old_answers"] = {}
                try:
                    item["new_answers"] = json.loads(item.get("new_answers_json") or "{}")
                except Exception:
                    item["new_answers"] = {}
                edits.append(item)
            return edits

    async def get_user_editable_submissions(
        self,
        form_id: int,
        user_id: int,
        guild_id: int,
    ) -> List[Dict[str, Any]]:
        """Returns the user's submissions that are still eligible for editing (status in submitted/pending)."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT * FROM form_submissions
                WHERE form_id = ? AND guild_id = ? AND user_id = ? AND status IN ('submitted', 'pending')
                ORDER BY id DESC
            """, (form_id, guild_id, user_id))
            rows = await cursor.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["answers"] = json.loads(item.get("answers_json") or "{}")
                except Exception:
                    item["answers"] = {}
                results.append(item)
            return results

    async def update_submission_answers(
        self,
        sub_id: int,
        guild_id: int,
        user_id: int,
        answers: Dict[str, Any],
    ) -> Tuple[bool, List[Dict[str, Any]], str]:
        """
        Atomically updates a user's submission answers while enforcing unique-field constraints
        (excluding the submission being edited). Returns (success, conflicts, reason).
        """
        await self.init_db()
        answers_str = json.dumps(answers, ensure_ascii=False)
        async with self.get_connection() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                cur = await db.execute(
                    "SELECT id, form_id, user_id, status, answers_json FROM form_submissions WHERE id = ? AND guild_id = ?",
                    (sub_id, guild_id)
                )
                row = await cur.fetchone()
                if not row or row["user_id"] != user_id:
                    await db.rollback()
                    return False, [], "not_found"
                if row["status"] not in ("submitted", "pending"):
                    await db.rollback()
                    return False, [], "reviewed"

                form_id = row["form_id"]
                cur_all_q = await db.execute(
                    "SELECT id, label, is_unique FROM form_questions WHERE form_id = ? ORDER BY position ASC, id ASC",
                    (form_id,)
                )
                all_qs = [dict(r) for r in await cur_all_q.fetchall()]
                unique_qs = [q for q in all_qs if q.get("is_unique")]
                conflicts = await self._collect_unique_conflicts(
                    db, form_id, unique_qs, answers, exclude_sub_id=sub_id
                )
                if conflicts:
                    await db.rollback()
                    return False, conflicts, "duplicate"

                old_answers_str = row["answers_json"] or "{}"
                try:
                    old_answers = json.loads(old_answers_str)
                except Exception:
                    old_answers = {}

                changed_fields: List[Dict[str, Any]] = []
                for q in all_qs:
                    qid_str = str(q["id"])
                    old_val = old_answers.get(qid_str) if qid_str in old_answers else old_answers.get(q["id"])
                    new_val = answers.get(qid_str) if qid_str in answers else answers.get(q["id"])
                    old_text = "" if old_val is None else str(old_val)
                    new_text = "" if new_val is None else str(new_val)
                    if old_text != new_text:
                        changed_fields.append({
                            "question_id": q["id"],
                            "label": q["label"],
                            "old_value": old_text,
                            "new_value": new_text,
                        })

                if not changed_fields:
                    await db.commit()
                    return True, [], "ok"

                await db.execute("""
                    UPDATE form_submissions
                    SET answers_json = ?, edit_count = COALESCE(edit_count, 0) + 1, edited_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND guild_id = ?
                """, (answers_str, sub_id, guild_id))

                await db.execute("""
                    INSERT INTO form_submission_edits (
                        submission_id, form_id, guild_id, editor_id,
                        old_answers_json, new_answers_json, changed_fields_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    sub_id, form_id, guild_id, user_id,
                    old_answers_str, answers_str, json.dumps(changed_fields, ensure_ascii=False)
                ))

                await db.execute("DELETE FROM form_unique_values WHERE submission_id = ?", (sub_id,))
                if unique_qs:
                    conflict = await self._insert_unique_values_for_submission(db, form_id, sub_id, unique_qs, answers)
                    if conflict:
                        await db.rollback()
                        return False, [conflict], "duplicate"

                await db.commit()
                return True, [], "ok"
            except Exception:
                await db.rollback()
                raise

    async def get_submission_edits(self, sub_id: int, guild_id: int) -> List[Dict[str, Any]]:
        """Returns the chronological edit audit log (newest first) for a submission."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT id, submission_id, form_id, guild_id, editor_id,
                       old_answers_json, new_answers_json, changed_fields_json, edited_at
                FROM form_submission_edits
                WHERE submission_id = ? AND guild_id = ?
                ORDER BY id DESC
            """, (sub_id, guild_id))
            rows = await cursor.fetchall()
            edits: List[Dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                try:
                    item["changed_fields"] = json.loads(item.get("changed_fields_json") or "[]")
                except Exception:
                    item["changed_fields"] = []
                try:
                    item["old_answers"] = json.loads(item.get("old_answers_json") or "{}")
                except Exception:
                    item["old_answers"] = {}
                try:
                    item["new_answers"] = json.loads(item.get("new_answers_json") or "{}")
                except Exception:
                    item["new_answers"] = {}
                edits.append(item)
            return edits

    async def create_submission(
        self,
        form_id: int,
        guild_id: int,
        user_id: int,
        user_name: str,
        user_discriminator: str,
        user_avatar_url: Optional[str],
        answers: Dict[str, Any],
        status: str = "submitted",
        dest_message_id: Optional[int] = None
    ) -> int:
        """Creates a new submission record."""
        await self.init_db()
        answers_str = json.dumps(answers, ensure_ascii=False)
        async with self.get_connection() as db:
            cursor = await db.execute("""
                INSERT INTO form_submissions (
                    form_id, guild_id, user_id, user_name, user_discriminator,
                    user_avatar_url, status, answers_json, dest_message_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                form_id, guild_id, user_id, user_name, user_discriminator,
                user_avatar_url, status, answers_str, dest_message_id
            ))
            sub_id = cursor.lastrowid
            if status != "rejected":
                cur_q = await db.execute(
                    "SELECT id, label FROM form_questions WHERE form_id = ? AND is_unique = 1",
                    (form_id,)
                )
                unique_qs = [dict(r) for r in await cur_q.fetchall()]
                if unique_qs:
                    await self._insert_unique_values_for_submission(
                        db, form_id, sub_id, unique_qs, answers, ignore_conflicts=True
                    )
            await db.commit()
            return sub_id

    async def get_submission(self, sub_id: int, guild_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Retrieves a single submission, optionally scoped by guild_id."""
        await self.init_db()
        async with self.get_connection() as db:
            if guild_id is not None:
                cursor = await db.execute(
                    "SELECT * FROM form_submissions WHERE id = ? AND guild_id = ?",
                    (sub_id, guild_id)
                )
            else:
                cursor = await db.execute(
                    "SELECT * FROM form_submissions WHERE id = ?",
                    (sub_id,)
                )
            row = await cursor.fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["answers"] = json.loads(res.get("answers_json") or "{}")
            except Exception:
                res["answers"] = {}
            return res

    async def get_submission_by_dest_msg(self, message_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves a submission by its destination Discord message ID."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT * FROM form_submissions WHERE dest_message_id = ?",
                (message_id,)
            )
            row = await cursor.fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["answers"] = json.loads(res.get("answers_json") or "{}")
            except Exception:
                res["answers"] = {}
            return res

    async def list_submissions(
        self,
        guild_id: int,
        form_id: int,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0
    ) -> List[Dict[str, Any]]:
        """Lists submissions for a form with optional status filter and pagination."""
        await self.init_db()
        async with self.get_connection() as db:
            sql = "SELECT * FROM form_submissions WHERE form_id = ? AND guild_id = ?"
            params: List[Any] = [form_id, guild_id]
            if status and status.lower() != "all":
                sql += " AND status = ?"
                params.append(status.lower())

            sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
            params.extend([max(1, limit), max(0, offset)])

            cursor = await db.execute(sql, params)
            rows = await cursor.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["answers"] = json.loads(item.get("answers_json") or "{}")
                except Exception:
                    item["answers"] = {}
                results.append(item)
            return results

    async def count_user_submissions(self, form_id: int, user_id: int) -> int:
        """Counts how many submissions a specific user has made for a given form."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM form_submissions WHERE form_id = ? AND user_id = ?",
                (form_id, user_id)
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_last_user_submission_time(self, form_id: int, user_id: int) -> Optional[datetime]:
        """Gets timestamp of the user's most recent submission for cooldown calculation."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "SELECT created_at FROM form_submissions WHERE form_id = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                (form_id, user_id)
            )
            row = await cursor.fetchone()
            if not row or not row[0]:
                return None
            try:
                # Handle SQLite timestamp parsing (CURRENT_TIMESTAMP stores UTC without tz suffix)
                ts_str = row[0]
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except Exception:
                return None

    async def get_submission_stats(self, guild_id: int, form_id: int) -> Dict[str, int]:
        """Aggregates submission statistics for a form."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                SELECT 
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                    SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected,
                    SUM(CASE WHEN status = 'submitted' THEN 1 ELSE 0 END) AS submitted
                FROM form_submissions
                WHERE form_id = ? AND guild_id = ?
            """, (form_id, guild_id))
            row = await cursor.fetchone()
            if not row:
                return {"total": 0, "pending": 0, "approved": 0, "rejected": 0, "submitted": 0}
            return {
                "total": row[0] or 0,
                "pending": row[1] or 0,
                "approved": row[2] or 0,
                "rejected": row[3] or 0,
                "submitted": row[4] or 0
            }

    async def update_submission_status(
        self,
        sub_id: int,
        status: str,
        reviewer_id: int,
        reviewer_name: str,
        review_note: Optional[str] = None
    ) -> bool:
        """Updates review status of a submission."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute("""
                UPDATE form_submissions 
                SET status = ?, reviewer_id = ?, reviewer_name = ?, review_note = ?, reviewed_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (status, reviewer_id, reviewer_name, review_note, sub_id))
            updated = cursor.rowcount > 0
            if updated and status == "rejected":
                await db.execute("DELETE FROM form_unique_values WHERE submission_id = ?", (sub_id,))
            await db.commit()
            return updated

    async def update_submission_dest_msg(self, sub_id: int, message_id: int) -> bool:
        """Updates the destination message ID of a submission."""
        await self.init_db()
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE form_submissions SET dest_message_id = ? WHERE id = ?",
                (message_id, sub_id)
            )
            await db.commit()
            return cursor.rowcount > 0
