"""A derived index of runs, artifact hashes, and decision citations. The JSON records remain the source of truth."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from proteinrouter.flow.decisions import cited_run


class SubstrateIndex:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, name TEXT, status TEXT, parent_run_id TEXT, submitted_by TEXT, created TEXT
            )"""
        )
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS artifacts (
                sha256 TEXT NOT NULL, run_id TEXT NOT NULL, step_id TEXT NOT NULL, name TEXT NOT NULL, nbytes INTEGER NOT NULL,
                PRIMARY KEY (sha256, run_id, step_id, name)
            )"""
        )
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY, author TEXT, phase TEXT, rule_kind TEXT, created TEXT,
                stale INTEGER NOT NULL DEFAULT 0, stale_reason TEXT, stale_because TEXT
            )"""
        )
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS citations (
                decision_id TEXT NOT NULL, ref TEXT NOT NULL, run_id TEXT, contribution TEXT NOT NULL,
                PRIMARY KEY (decision_id, ref)
            )"""
        )
        for name, decl in (
            ("stale", "INTEGER NOT NULL DEFAULT 0"),
            ("stale_reason", "TEXT"),
            ("stale_by", "TEXT"),
            ("stale_at", "TEXT"),
        ):
            self._add_column("runs", name, decl)
        self._db.execute("CREATE INDEX IF NOT EXISTS artifacts_by_sha ON artifacts(sha256)")
        self._db.execute("CREATE INDEX IF NOT EXISTS citations_by_run ON citations(run_id)")
        self._fts = False
        try:
            self._db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(title, body, ref UNINDEXED, kind UNINDEXED, tokenize='unicode61')"
            )
            self._fts = True
        except sqlite3.OperationalError:
            self._fts = False
        self._db.commit()

    def _add_column(self, table: str, name: str, decl: str) -> None:
        have = {row[1] for row in self._db.execute(f"PRAGMA table_info({table})")}
        if name not in have:
            self._db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def upsert(self, state: dict[str, Any]) -> None:
        run_id = state.get("id")
        if not isinstance(run_id, str):
            return
        stale = 1 if state.get("stale") is True else 0
        with self._db:
            self._db.execute(
                "INSERT INTO runs (id, name, status, parent_run_id, submitted_by, created, stale, stale_reason, stale_by, stale_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, status=excluded.status, parent_run_id=excluded.parent_run_id, "
                "submitted_by=excluded.submitted_by, created=excluded.created, stale=excluded.stale, "
                "stale_reason=excluded.stale_reason, stale_by=excluded.stale_by, stale_at=excluded.stale_at",
                (
                    run_id,
                    state.get("name"),
                    state.get("status"),
                    state.get("parent_run_id"),
                    state.get("submitted_by"),
                    state.get("created"),
                    stale,
                    state.get("stale_reason"),
                    state.get("stale_by"),
                    state.get("stale_at"),
                ),
            )
            self._db.execute("DELETE FROM artifacts WHERE run_id = ?", (run_id,))
            rows = []
            steps = state.get("steps") or {}
            if isinstance(steps, dict):
                for sid, step in steps.items():
                    if not isinstance(step, dict):
                        continue
                    for call in (step.get("provenance") or {}).get("calls") or []:
                        if not isinstance(call, dict):
                            continue
                        for artifact in call.get("artifacts") or []:
                            if isinstance(artifact, dict) and isinstance(artifact.get("sha256"), str):
                                rows.append((artifact["sha256"], run_id, sid, artifact.get("name") or "", int(artifact.get("bytes") or 0)))
            self._db.executemany("INSERT OR REPLACE INTO artifacts (sha256, run_id, step_id, name, nbytes) VALUES (?,?,?,?,?)", rows)
            name = state.get("name") if isinstance(state.get("name"), str) else ""
            self._sync_doc(f"run:{run_id}", "run", name, name)

    def upsert_decision(self, record: dict[str, Any]) -> None:
        decision_id = record.get("id")
        if not isinstance(decision_id, str):
            return
        stale = 1 if record.get("stale") is True else 0
        with self._db:
            self._db.execute(
                "INSERT INTO decisions (id, author, phase, rule_kind, created, stale, stale_reason, stale_because) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET author=excluded.author, phase=excluded.phase, rule_kind=excluded.rule_kind, "
                "created=excluded.created, stale=excluded.stale, stale_reason=excluded.stale_reason, stale_because=excluded.stale_because",
                (
                    decision_id,
                    record.get("author"),
                    record.get("phase"),
                    record.get("rule_kind"),
                    record.get("created_at"),
                    stale,
                    record.get("stale_reason"),
                    record.get("stale_because"),
                ),
            )
            self._db.execute("DELETE FROM citations WHERE decision_id = ?", (decision_id,))
            rows = []
            for citation in record.get("citations") or []:
                if isinstance(citation, dict) and isinstance(citation.get("ref"), str):
                    ref = citation["ref"]
                    rows.append((decision_id, ref, cited_run(ref), citation.get("contribution") or ""))
            self._db.executemany(
                "INSERT OR REPLACE INTO citations (decision_id, ref, run_id, contribution) VALUES (?,?,?,?)", rows
            )
            choice = record.get("choice") if isinstance(record.get("choice"), str) else ""
            reason = record.get("reason") if isinstance(record.get("reason"), str) else ""
            phase = record.get("phase") if isinstance(record.get("phase"), str) else ""
            self._sync_doc(f"dec:{decision_id}", "decision", choice or phase, " ".join(part for part in (choice, reason, phase) if part))

    def runs_for_sha(self, digest: str) -> list[dict[str, Any]]:
        cur = self._db.execute(
            "SELECT run_id, step_id, name FROM artifacts WHERE sha256 = ? ORDER BY run_id, step_id, name", (digest,)
        )
        return [{"run_id": r[0], "step_id": r[1], "name": r[2]} for r in cur.fetchall()]

    def shares_of(self, run_id: str) -> list[dict[str, Any]]:
        """Other runs that hold a byte-identical artifact."""
        cur = self._db.execute(
            """SELECT DISTINCT a2.run_id, a2.step_id, a2.name, a2.sha256
               FROM artifacts a1
               JOIN artifacts a2 ON a1.sha256 = a2.sha256
               WHERE a1.run_id = ? AND a2.run_id != ?
               ORDER BY a2.run_id, a2.step_id, a2.name""",
            (run_id, run_id),
        )
        return [{"run_id": r[0], "step_id": r[1], "name": r[2], "sha256": r[3]} for r in cur.fetchall()]

    def citing(self, run_id: str) -> list[str]:
        cur = self._db.execute(
            "SELECT DISTINCT decision_id FROM citations WHERE run_id = ? ORDER BY decision_id", (run_id,)
        )
        return [r[0] for r in cur.fetchall()]

    def run(self, run_id: str) -> dict[str, Any] | None:
        cur = self._db.execute(
            "SELECT id, name, status, parent_run_id, stale, stale_reason, stale_by, stale_at FROM runs WHERE id = ?",
            (run_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "name": row[1],
            "status": row[2],
            "parent_run_id": row[3],
            "stale": bool(row[4]),
            "stale_reason": row[5],
            "stale_by": row[6],
            "stale_at": row[7],
        }

    def clear(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM citations")
            self._db.execute("DELETE FROM decisions")
            self._db.execute("DELETE FROM artifacts")
            self._db.execute("DELETE FROM runs")
            if self._fts:
                self._db.execute("DELETE FROM docs")

    def forget_run(self, run_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM artifacts WHERE run_id = ?", (run_id,))
            self._db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            if self._fts:
                self._db.execute("DELETE FROM docs WHERE ref = ?", (f"run:{run_id}",))

    def search(self, query: str, kind: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        """Citation-weighted full-text search. A run cited by a live decision ranks above an uncited match."""
        tokens = re.findall(r"[A-Za-z0-9]{2,}", query.casefold())
        if not tokens:
            return []
        if not self._fts:
            return self._search_like(" ".join(tokens), kind, limit)
        match = " AND ".join('"' + token + '"' for token in tokens[:8])
        try:
            rows = list(self._db.execute("SELECT ref, kind, title, bm25(docs) FROM docs WHERE docs MATCH ?", (match,)))
        except sqlite3.OperationalError:
            return self._search_like(" ".join(tokens), kind, limit)
        weights = self._citation_weight()
        stale = {row[0] for row in self._db.execute("SELECT id FROM decisions WHERE stale = 1")}
        scored = []
        for ref, row_kind, title, rank in rows:
            if kind and row_kind != kind:
                continue
            boost = 0.0
            if row_kind == "run" and isinstance(ref, str) and ref.startswith("run:"):
                boost = 2.0 * weights.get(ref[4:], 0.0)
            if row_kind == "decision" and isinstance(ref, str) and ref.startswith("dec:") and ref[4:] in stale:
                boost -= 5.0
            scored.append((-(rank or 0.0) + boost, {"ref": ref, "title": title or "", "kind": row_kind}))
        scored.sort(key=lambda item: (-item[0], item[1]["ref"]))
        return [item for _, item in scored[: max(1, min(limit, 8))]]

    def _sync_doc(self, ref: str, kind: str, title: str, body: str) -> None:
        if not self._fts:
            return
        self._db.execute("DELETE FROM docs WHERE ref = ?", (ref,))
        self._db.execute("INSERT INTO docs(title, body, ref, kind) VALUES (?,?,?,?)", (title, body, ref, kind))

    def _citation_weight(self) -> dict[str, float]:
        now = datetime.now(timezone.utc)
        cur = self._db.execute(
            """SELECT c.run_id, r.created, COUNT(*)
               FROM citations c
               JOIN decisions d ON d.id = c.decision_id AND d.stale = 0
               LEFT JOIN runs r ON r.id = c.run_id
               WHERE c.run_id IS NOT NULL
               GROUP BY c.run_id, r.created"""
        )
        weights: dict[str, float] = {}
        for run_id, created, count in cur:
            age_days = 0.0
            if isinstance(created, str):
                try:
                    stamp = datetime.fromisoformat(created)
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    age_days = max(0.0, (now - stamp).total_seconds() / 86400.0)
                except ValueError:
                    age_days = 0.0
            weights[run_id] = float(count) / (1.0 + age_days / 14.0)
        return weights

    def _search_like(self, needle: str, kind: str | None, limit: int) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        folded = needle.casefold()
        if kind in (None, "run"):
            for run_id, name in self._db.execute("SELECT id, name FROM runs"):
                title = name or ""
                if folded in str(title).casefold():
                    found.append({"ref": f"run:{run_id}", "title": title, "kind": "run"})
        if kind in (None, "decision"):
            for decision_id, phase in self._db.execute("SELECT id, phase FROM decisions"):
                title = phase or ""
                if folded in str(title).casefold():
                    found.append({"ref": f"dec:{decision_id}", "title": title, "kind": "decision"})
        return found[: max(1, min(limit, 8))]

    def _ensure_alias_table(self) -> None:
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS aliases (
                namespace TEXT NOT NULL,
                label TEXT NOT NULL,
                candidate_id TEXT NOT NULL,
                PRIMARY KEY (namespace, label)
            )"""
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS aliases_by_candidate ON aliases(candidate_id)")
        self._db.commit()

    def remember_alias(self, candidate_id: str, namespace: str, label: str) -> None:
        """Record a display label for a candidate_id. The same label cannot move to another id."""
        self._ensure_alias_table()
        with self._db:
            row = self._db.execute(
                "SELECT candidate_id FROM aliases WHERE namespace = ? AND label = ?",
                (namespace, label),
            ).fetchone()
            if row is not None:
                if row[0] != candidate_id:
                    raise ValueError(f"label {label!r} in namespace {namespace!r} already names {row[0]}")
                return
            self._db.execute(
                "INSERT INTO aliases (namespace, label, candidate_id) VALUES (?,?,?)",
                (namespace, label, candidate_id),
            )

    def alias_candidate(self, namespace: str, label: str) -> str | None:
        """The candidate_id a display label currently names."""
        self._ensure_alias_table()
        row = self._db.execute(
            "SELECT candidate_id FROM aliases WHERE namespace = ? AND label = ?",
            (namespace, label),
        ).fetchone()
        self._db.commit()
        return None if row is None else row[0]

    def aliases_for(self, candidate_id: str) -> list[dict[str, str]]:
        """Labels for one candidate. The join key is candidate_id."""
        self._ensure_alias_table()
        rows = self._db.execute(
            "SELECT namespace, label FROM aliases WHERE candidate_id = ? ORDER BY namespace, label",
            (candidate_id,),
        ).fetchall()
        self._db.commit()
        return [{"candidate_id": candidate_id, "namespace": row[0], "label": row[1]} for row in rows]

    def load_aliases(self, root: Path) -> None:
        """Rebuild alias rows from runs/_aliases. The JSON files stay the source of truth."""
        import json

        self._ensure_alias_table()
        with self._db:
            self._db.execute("DELETE FROM aliases")
        directory = Path(root) / "_aliases"
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("seq_*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or record.get("candidate_id") != path.stem:
                continue
            for alias in record.get("aliases") or []:
                if not isinstance(alias, dict):
                    continue
                namespace, label = alias.get("namespace"), alias.get("label")
                if isinstance(namespace, str) and isinstance(label, str):
                    self.remember_alias(path.stem, namespace, label)


def reindex(root: Path) -> int:
    """Rebuild the index from state.json and decision files. Returns how many runs were read."""
    from proteinrouter.flow.decisions import iter_records
    from proteinrouter.flow.engine import RUN_ID_RE, _read_json

    index = SubstrateIndex(root / "_index" / "substrate.db")
    index.clear()
    count = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for run_dir in entries:
        if not run_dir.is_dir() or not RUN_ID_RE.fullmatch(run_dir.name):
            continue
        try:
            state = _read_json(run_dir / "state.json")
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(state, dict):
            index.upsert(state)
            count += 1
    for record in iter_records(root):
        index.upsert_decision(record)
    index.load_aliases(root)
    return count
