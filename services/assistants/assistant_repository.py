"""Versioned synthetic guidance, conversations, and transactional local case tools."""
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


class Conflict(Exception):
    pass


class Repository:
    def __init__(self, directory: Path, guidance_path: Path, case_prefix: str = "CASE"):
        directory.mkdir(parents=True, exist_ok=True)
        self.case_prefix = case_prefix
        self.path = directory / "assistant.sqlite3"
        self.guidance = json.loads(guidance_path.read_text())
        self.sources = {source["id"]: source for source in self.guidance["sources"]}
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE VIRTUAL TABLE IF NOT EXISTS guidance_search USING fts5(source_id UNINDEXED, title, text);
                CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, messages TEXT NOT NULL DEFAULT '[]', active_run TEXT);
                CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, session_id TEXT NOT NULL, question TEXT NOT NULL, run_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cases(id TEXT PRIMARY KEY, run_id TEXT UNIQUE NOT NULL, request_hash TEXT NOT NULL, data TEXT NOT NULL);
            """)
            db.execute("DELETE FROM guidance_search")
            db.executemany("INSERT INTO guidance_search VALUES (?, ?, ?)", [
                (item["id"], item["title"], item["text"]) for item in self.sources.values()
            ])
            db.execute("UPDATE sessions SET active_run = NULL")

    @contextmanager
    def connection(self):
        with sqlite3.connect(self.path, timeout=5) as db:
            db.row_factory = sqlite3.Row
            yield db

    def search(self, query: str) -> list[dict]:
        words = re.findall(r"[A-Za-z0-9]+", query)[:24]
        expression = " OR ".join(f'"{word}"' for word in words)
        if not expression:
            return []
        with self.connection() as db:
            rows = db.execute(
                "SELECT source_id FROM guidance_search WHERE guidance_search MATCH ? ORDER BY rank LIMIT 4", (expression,)
            ).fetchall()
        return [self.sources[row["source_id"]] for row in rows]

    def program(self, program_id: str) -> dict:
        return next((item for item in self.guidance["programs"] if item["id"] == program_id), {"error": "Unknown program"})

    def create_session(self) -> dict:
        session_id = str(uuid.uuid4())
        with self.connection() as db:
            db.execute("INSERT INTO sessions(id) VALUES (?)", (session_id,))
        return self.session(session_id)

    def session(self, session_id: str) -> dict | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return {"id": row["id"], "messages": json.loads(row["messages"]), "active_run": row["active_run"]} if row else None

    def reserve_turn(self, session_id: str, request_id: str, question: str, run_id: str) -> tuple[str, bool]:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
            if previous:
                if previous["question"] != question or previous["session_id"] != session_id:
                    raise Conflict("This request identifier was already used for a different question.")
                return previous["run_id"], False
            session = db.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if session is None:
                raise KeyError(session_id)
            if session["active_run"]:
                raise Conflict("Wait for the current answer or cancel it before asking another question.")
            db.execute("INSERT INTO requests VALUES (?, ?, ?, ?)", (request_id, session_id, question, run_id))
            db.execute("UPDATE sessions SET active_run = ? WHERE id = ?", (run_id, session_id))
        return run_id, True

    def finish_turn(self, session_id: str, run_id: str, question: str, result: dict | None):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT messages, active_run FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not row or row["active_run"] != run_id:
                return
            messages = json.loads(row["messages"])
            if result is not None:
                messages.extend([
                    {"role": "user", "content": question, "run_id": run_id},
                    {"role": "assistant", "content": result["answer"], "run_id": run_id, "result": result},
                ])
            db.execute("UPDATE sessions SET messages = ?, active_run = NULL WHERE id = ?", (json.dumps(messages[-24:]), session_id))

    def create_case(self, run_id: str, result: dict, reason: str) -> dict:
        request_hash = hashlib.sha256(reason.encode()).hexdigest()
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM cases WHERE run_id = ?", (run_id,)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise Conflict("A handoff already exists for this answer. Open its existing case.")
                return json.loads(existing["data"])
            case_id = f"{self.case_prefix}-{uuid.uuid4().hex[:8].upper()}"
            case = {
                "id": case_id, "run_id": run_id, "status": "Awaiting staff review", "synthetic": True,
                "created_at": datetime.now(UTC).isoformat(), "reason": reason,
                "question": result["question"], "summary": result["answer"],
                "citations": result["citations"], "guidance_version": result["guidance_version"],
            }
            db.execute("INSERT INTO cases VALUES (?, ?, ?, ?)", (case_id, run_id, request_hash, json.dumps(case)))
        return case

    def cases(self) -> list[dict]:
        with self.connection() as db:
            return [json.loads(row["data"]) for row in db.execute("SELECT data FROM cases ORDER BY rowid DESC LIMIT 50")]
