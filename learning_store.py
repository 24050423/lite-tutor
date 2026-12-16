"""Transactional local learning data. Start in the same directory as the legacy JSON files."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import study

DB = Path("learning.sqlite3")
SCHEMA = (
    "CREATE TABLE objects(kind TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(kind,id))",
    "CREATE INDEX by_topic ON objects(kind,json_extract(data,'$.topic_id'))",
    "CREATE TABLE attempts(sid TEXT NOT NULL, quiz_id TEXT UNIQUE, course TEXT, data TEXT NOT NULL)",
    "CREATE INDEX by_session ON attempts(sid)",
    "CREATE INDEX by_course ON attempts(course)",
    "CREATE TABLE jobs(id TEXT PRIMARY KEY, operation TEXT, payload TEXT, status TEXT, result TEXT)",
    "CREATE INDEX by_status ON jobs(status)",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def put(conn, kind, key, data):
    conn.execute("INSERT INTO objects VALUES(?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data",
                 (kind, key, encode(data)))


def get(kind, key):
    with connect() as db:
        row = db.execute("SELECT data FROM objects WHERE kind=? AND id=?", (kind, key)).fetchone()
        return json.loads(row[0]) if row else None


def objects(db, kind):
    return {key: json.loads(data) for key, data in db.execute(
        "SELECT id,data FROM objects WHERE kind=? ORDER BY rowid", (kind,))}


def topic_quizzes(db, topic_id):
    rows = db.execute("SELECT data FROM objects WHERE kind='quizzes' AND json_extract(data,'$.topic_id')=? "
                      "ORDER BY rowid", (topic_id,))
    return [json.loads(row[0]) for row in rows]


def snapshot(db):
    return {kind: objects(db, kind) for kind in ("courses", "quizzes", "review")}


def _insert(db, sid, record):
    db.execute("INSERT INTO attempts VALUES(?,?,?,?)",
               (sid, record.get("quiz_id"), record.get("course_id"), encode(record)))


def sessions(db):
    result = {}
    for sid, data in db.execute("SELECT sid,data FROM attempts ORDER BY rowid"):
        result.setdefault(sid, []).append(json.loads(data))
    return result


def initialize(db):
    for sql in SCHEMA:
        db.execute(sql)
    legacy = study.read_study(DB.parent / "study_db.json")
    path = DB.parent / "learning_db.json"
    history = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    for kind in ("courses", "quizzes", "review"):
        for key, value in legacy[kind].items():
            put(db, kind, key, value)
    for sid, records in history.items():
        if not isinstance(records, list):
            raise ValueError("答题记录格式无效")
        for record in records:
            _insert(db, sid, record)
    if snapshot(db) != legacy or sessions(db) != {k: v for k, v in history.items() if v}:
        raise ValueError("迁移核对失败，原文件未改动")
    db.execute("PRAGMA user_version=1")


@contextmanager
def connect(*, write=False):
    # Adapted from DeepTutor PracticeStore.connect. See vendor/deeptutor/UPSTREAM.md.
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        with db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("不支持的学习库版本")
            db.execute("BEGIN IMMEDIATE" if write or not version else "BEGIN")
            if not version and not db.execute("PRAGMA user_version").fetchone()[0]:
                initialize(db)
            yield db
    finally:
        db.close()


def attempts(*, session=None, course=None, pending=True):
    with connect() as db:
        if course is not None:
            rows = db.execute("SELECT data FROM attempts WHERE course=? ORDER BY rowid", (course,))
        else:
            rows = db.execute("SELECT data FROM attempts WHERE sid=? ORDER BY rowid", (session,))
        result = [json.loads(row[0]) for row in rows]
    return [r for r in result if pending or not r.get("pending")]


def attempt(quiz_id):
    with connect() as db:
        row = db.execute("SELECT data FROM attempts WHERE quiz_id=?", (quiz_id,)).fetchone()
        return json.loads(row[0]) if row else None


def save_attempt(sid, record):
    """First final answer wins, pending may only be resolved by its owner."""
    with connect(write=True) as db:
        key = record["quiz_id"]
        row = db.execute("SELECT sid,data FROM attempts WHERE quiz_id=?", (key,)).fetchone()
        if row:
            prior = json.loads(row["data"])
            if not prior.get("pending"):
                return prior
            if row["sid"] != sid or (prior["answer"] != record["answer"] and not prior.get("clarify")):
                raise ValueError("待评分答案冲突")
            db.execute("DELETE FROM attempts WHERE quiz_id=?", (key,))
        _insert(db, sid, record)
    return None


def clear_session(sid):
    with connect(write=True) as db:
        tasks = db.execute("SELECT id,status FROM jobs WHERE operation IN ('grade','submit') AND "
                           "COALESCE(NULLIF(json_extract(payload,'$.session_id'),''),'default')=?", (sid,)).fetchall()
        if any(row["status"] in ("queued", "running") for row in tasks):
            raise ValueError("本会话的评分任务仍在进行，完成后再删除")
        db.executemany("DELETE FROM jobs WHERE id=?", [(row["id"],) for row in tasks])
        return db.execute("DELETE FROM attempts WHERE sid=?", (sid,)).rowcount


def export(folder):
    with connect() as db:
        data = snapshot(db)
        history = sessions(db)
        papers = objects(db, "papers")
    folder.mkdir()
    for name, value in (("study_db", data), ("learning_db", history), ("papers", papers)):
        study.write_json(folder / (name + ".json"), value)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path)
    options = parser.parse_args()
    if options.export:
        export(options.export)
    else:
        with connect() as conn:
            print("SQLite integrity:", conn.execute("PRAGMA integrity_check").fetchone()[0])
