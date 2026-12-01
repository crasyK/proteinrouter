"""A derived index of runs, artifact hashes, and decision citations. The JSON records remain the source of truth."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from proteinrouter.flow.decisions import STEP_REF_RE, cited_run

_CAND_ID = re.compile(r"seq_[0-9a-f]{16}")
_CAL_ID = re.compile(r"c-[0-9a-f]{12}")
_CAL_SLUG = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_DECISION_ID = re.compile(r"d-[0-9a-f]{8,16}")
_CITATION_HOPS = 3
_NOT_DECISION_DIRS = frozenset({"rules", "panels", "calibration_sets"})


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
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS candidates (
                id TEXT PRIMARY KEY, title TEXT, body TEXT, created TEXT
            )"""
        )
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS calibrations (
                id TEXT PRIMARY KEY, title TEXT, body TEXT, created TEXT
            )"""
        )
        for name, decl in (
            ("stale", "INTEGER NOT NULL DEFAULT 0"),
            ("stale_reason", "TEXT"),
            ("stale_by", "TEXT"),
            ("stale_at", "TEXT"),
            ("stale_because", "TEXT"),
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
        because = state.get("stale_because") if isinstance(state.get("stale_because"), str) else None
        with self._db:
            self._db.execute(
                "INSERT INTO runs (id, name, status, parent_run_id, submitted_by, created, stale, stale_reason, stale_by, stale_at, stale_because) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, status=excluded.status, parent_run_id=excluded.parent_run_id, "
                "submitted_by=excluded.submitted_by, created=excluded.created, stale=excluded.stale, "
                "stale_reason=excluded.stale_reason, stale_by=excluded.stale_by, stale_at=excluded.stale_at, "
                "stale_because=excluded.stale_because",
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
                    because,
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
            "SELECT id, name, status, parent_run_id, stale, stale_reason, stale_by, stale_at, stale_because FROM runs WHERE id = ?",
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
            "stale_because": row[8],
        }

    def clear(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM citations")
            self._db.execute("DELETE FROM decisions")
            self._db.execute("DELETE FROM artifacts")
            self._db.execute("DELETE FROM runs")
            self._db.execute("DELETE FROM candidates")
            self._db.execute("DELETE FROM calibrations")
            if self._fts:
                self._db.execute("DELETE FROM docs")

    def forget_run(self, run_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM artifacts WHERE run_id = ?", (run_id,))
            self._db.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            if self._fts:
                self._db.execute("DELETE FROM docs WHERE ref = ?", (f"run:{run_id}",))

    def search(self, query: str, kind: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        """Citation-weighted full-text search. A cited run, candidate, or calibration ranks above an uncited match."""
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
            boost = weights.get(ref, 0.0) if isinstance(ref, str) else 0.0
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
        """Decaying score for each cited run, step, candidate, and calibration.

        A live decision that cites the entity counts. If decision B cites decision A, the entities A cites
        gain B as well, out to 3 hops. Each distinct live decision applies ``s = s + 0.5 * (1 - s)``,
        then the score halves every 14 days of the entity's age. A stale decision does not count and
        does not pass a later hop. A step citation also scores the run it belongs to.
        """
        now = datetime.now(timezone.utc)
        citers: dict[str, set[str]] = {}
        for decision_id, ref, run_id in self._db.execute(
            """SELECT c.decision_id, c.ref, c.run_id
               FROM citations c
               JOIN decisions d ON d.id = c.decision_id AND d.stale = 0"""
        ):
            if not isinstance(decision_id, str):
                continue
            if isinstance(ref, str) and ref:
                citers.setdefault(ref, set()).add(decision_id)
            if isinstance(run_id, str) and run_id:
                citers.setdefault(f"run:{run_id}", set()).add(decision_id)
        created: dict[str, str | None] = {}
        for entity_id, stamp in self._db.execute("SELECT id, created FROM runs"):
            created[f"run:{entity_id}"] = stamp if isinstance(stamp, str) else None
        for entity_id, stamp in self._db.execute("SELECT id, created FROM candidates"):
            created[f"cand:{entity_id}"] = stamp if isinstance(stamp, str) else None
        for entity_id, stamp in self._db.execute("SELECT id, created FROM calibrations"):
            created[f"cal:{entity_id}"] = stamp if isinstance(stamp, str) else None
        scores: dict[str, float] = {}
        for ref in citers:
            if not isinstance(ref, str) or ref.startswith("dec:"):
                continue
            seen: set[str] = set()
            frontier = [ref]
            for _hop in range(_CITATION_HOPS):
                nxt: list[str] = []
                for node in frontier:
                    for decision_id in citers.get(node, ()):
                        if decision_id in seen:
                            continue
                        seen.add(decision_id)
                        nxt.append(f"dec:{decision_id}")
                frontier = nxt
                if not frontier:
                    break
            if not seen:
                continue
            score = 0.0
            for _ in range(len(seen)):
                score = score + 0.5 * (1.0 - score)
            score *= 0.5 ** (_age_days(_created_of(ref, created), now) / 14.0)
            scores[ref] = score
        return scores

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
        if kind in (None, "candidate"):
            for cand_id, title, body in self._db.execute("SELECT id, title, body FROM candidates"):
                shown = title or ""
                if folded in f"{shown}\n{body or ''}".casefold():
                    found.append({"ref": f"cand:{cand_id}", "title": shown, "kind": "candidate"})
        if kind in (None, "calibration"):
            for cal_id, title, body in self._db.execute("SELECT id, title, body FROM calibrations"):
                shown = title or ""
                if folded in f"{shown}\n{body or ''}".casefold():
                    found.append({"ref": f"cal:{cal_id}", "title": shown, "kind": "calibration"})
        weights = self._citation_weight()
        found.sort(key=lambda item: (-weights.get(item["ref"], 0.0), item["ref"]))
        return found[: max(1, min(limit, 8))]

    def upsert_candidate(self, record: dict[str, Any]) -> None:
        """Index one candidate. Search refs it as ``cand:<candidate_id>``."""
        cand_id = record.get("candidate_id") if isinstance(record.get("candidate_id"), str) else record.get("id")
        if not isinstance(cand_id, str) or not _CAND_ID.fullmatch(cand_id):
            return
        title = _first_text(record, ("title", "label", "name")) or cand_id
        body = _first_text(record, ("body", "sequence", "text")) or title
        created = record.get("created") if isinstance(record.get("created"), str) else record.get("created_at")
        if not isinstance(created, str):
            created = None
        with self._db:
            self._db.execute(
                "INSERT INTO candidates (id, title, body, created) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, body=excluded.body, created=excluded.created",
                (cand_id, title, body, created),
            )
            self._sync_doc(f"cand:{cand_id}", "candidate", title, body)

    def upsert_calibration(self, record: dict[str, Any]) -> None:
        """Index one calibration set. Search refs it as ``cal:<id>``."""
        cal_id = record.get("id")
        if not isinstance(cal_id, str) or not (_CAL_ID.fullmatch(cal_id) or _CAL_SLUG.fullmatch(cal_id)):
            return
        title = _first_text(record, ("name", "title")) or cal_id
        parts = [title]
        for key in ("description", "body", "note"):
            value = record.get(key)
            if isinstance(value, str) and value.strip() and value.strip() not in parts:
                parts.append(value.strip())
        created = record.get("created") if isinstance(record.get("created"), str) else record.get("created_at")
        if not isinstance(created, str):
            created = None
        body = " ".join(parts)
        with self._db:
            self._db.execute(
                "INSERT INTO calibrations (id, title, body, created) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, body=excluded.body, created=excluded.created",
                (cal_id, title, body, created),
            )
            self._sync_doc(f"cal:{cal_id}", "calibration", title, body)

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


def _age_days(created: str | None, now: datetime) -> float:
    if not isinstance(created, str) or not created:
        return 0.0
    try:
        stamp = datetime.fromisoformat(created)
    except ValueError:
        return 0.0
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, (now - stamp).total_seconds() / 86400.0)


def _created_of(ref: str, created: dict[str, str | None]) -> str | None:
    if ref in created:
        return created[ref]
    step = STEP_REF_RE.match(ref)
    if step:
        return created.get(f"run:{step.group(1)}")
    return None


def _first_text(record: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _earlier(left: str | None, right: str | None) -> str | None:
    if not isinstance(left, str):
        return right if isinstance(right, str) else None
    if not isinstance(right, str):
        return left
    return left if left <= right else right


def _remember_candidate(found: dict[str, dict[str, Any]], cand_id: str, title: str, body: str, created: str | None) -> None:
    slot = found.get(cand_id)
    if slot is None:
        found[cand_id] = {"candidate_id": cand_id, "title": title, "body": body, "created": created}
        return
    if body and body not in slot["body"]:
        slot["body"] = f"{slot['body']} {body}".strip()
    if slot["title"] == cand_id and title != cand_id:
        slot["title"] = title
    slot["created"] = _earlier(slot.get("created"), created)


def _collect_candidates(state: dict[str, Any], found: dict[str, dict[str, Any]]) -> None:
    steps = state.get("steps")
    if not isinstance(steps, dict):
        return
    created = state.get("created") if isinstance(state.get("created"), str) else None
    run_name = state.get("name") if isinstance(state.get("name"), str) else ""
    for step in steps.values():
        if not isinstance(step, dict):
            continue
        prov = step.get("provenance")
        if not isinstance(prov, dict):
            continue
        blobs = [prov]
        calls = prov.get("calls")
        if isinstance(calls, list):
            blobs.extend(call for call in calls if isinstance(call, dict))
        for blob in blobs:
            cand_id = blob.get("candidate_id")
            if not isinstance(cand_id, str) or not _CAND_ID.fullmatch(cand_id):
                continue
            title = _first_text(blob, ("label", "name", "title")) or cand_id
            sequence = blob.get("sequence") if isinstance(blob.get("sequence"), str) else ""
            body = " ".join(part for part in (title, sequence.strip(), run_name, cand_id) if part)
            _remember_candidate(found, cand_id, title, body, created)


def _calibration_records(root: Path, read_json) -> list[dict[str, Any]]:
    base = root / "campaigns"
    if not base.is_dir():
        return []
    found = []
    slugs = sorted((path for path in base.iterdir() if path.is_dir() and not path.is_symlink()), key=lambda path: path.name)
    for slug in slugs:
        folder = slug / "calibration_sets"
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            stem = path.stem
            if not (_CAL_ID.fullmatch(stem) or _CAL_SLUG.fullmatch(stem)):
                continue
            try:
                record = read_json(path)
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(record, dict):
                continue
            # A slug file is a campaign calibration set only when it names itself.
            # A bare notes.json must not become a searchable calibration.
            if not _CAL_ID.fullmatch(stem) and record.get("id") != stem:
                continue
            item = dict(record)
            item["id"] = stem
            found.append(item)
    return found


def _campaign_decision_id(record: Any) -> str | None:
    """The id of a campaign JSON object that should be indexed as a decision."""
    if not isinstance(record, dict):
        return None
    decision_id = record.get("id")
    if not isinstance(decision_id, str) or not _DECISION_ID.fullmatch(decision_id):
        return None
    if not isinstance(record.get("choice"), str) or not isinstance(record.get("reason"), str):
        return None
    if not isinstance(record.get("citations"), list):
        return None
    return decision_id


def _campaign_decisions(root: Path, read_json, seen: set[str]) -> list[dict[str, Any]]:
    """Decision JSON under campaigns/<slug>/ whose id was not already loaded.

    A record counts when it has an id of ``d-`` plus 8 to 16 hex digits, a choice,
    a reason, and citations. Rule files, panel files, and calibration sets do not.
    ``seen`` holds ids already loaded from ``_decisions`` and is extended so a
    repeated campaign id is indexed once.
    """
    base = root / "campaigns"
    if not base.is_dir():
        return []
    found: list[dict[str, Any]] = []
    slugs = sorted((path for path in base.iterdir() if path.is_dir() and not path.is_symlink()), key=lambda path: path.name)
    for slug in slugs:
        for path in sorted(slug.rglob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            parts = path.relative_to(slug).parts
            if any(part in _NOT_DECISION_DIRS or part.startswith(".") or part == "__pycache__" for part in parts):
                continue
            try:
                record = read_json(path)
            except (OSError, ValueError, RecursionError):
                continue
            decision_id = _campaign_decision_id(record)
            if decision_id is None or decision_id in seen:
                continue
            seen.add(decision_id)
            found.append(record)
    return found


def reindex(root: Path) -> int:
    """Rebuild the index from state.json, decision files, and calibration JSON. Returns how many runs were read."""
    from proteinrouter.flow.decisions import iter_records
    from proteinrouter.flow.engine import RUN_ID_RE, _read_json

    index = SubstrateIndex(root / "_index" / "substrate.db")
    index.clear()
    count = 0
    candidates: dict[str, dict[str, Any]] = {}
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
            _collect_candidates(state, candidates)
            count += 1
    loaded: set[str] = set()
    for record in iter_records(root):
        index.upsert_decision(record)
        decision_id = record.get("id")
        if isinstance(decision_id, str):
            loaded.add(decision_id)
    for record in _campaign_decisions(root, _read_json, loaded):
        index.upsert_decision(record)
    for record in candidates.values():
        index.upsert_candidate(record)
    for record in _calibration_records(root, _read_json):
        index.upsert_calibration(record)
    index.load_aliases(root)
    return count
