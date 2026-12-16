"""Durable single-process work queue for the local FastAPI server."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from pydantic import BaseModel, Field
from fastapi import HTTPException

import learning_store as store


class Request(BaseModel):
    operation: Literal["quiz", "grade", "paper", "submit"]
    payload: dict
    request_id: uuid.UUID = Field(default_factory=uuid.uuid4)


class Queue:
    def __init__(self, execute):
        self.execute = execute
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="learning")

    def start(self):
        with store.connect(write=True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
            ids = [r[0] for r in db.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY rowid")]
        for key in ids:
            self.pool.submit(self.run, key)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def lookup(self, key):
        with store.connect() as db:
            row = db.execute("SELECT status,result FROM jobs WHERE id=?", (key,)).fetchone()
        if row is None:
            raise HTTPException(404, "任务不存在")
        return {"job_id": key, "status": row["status"],
                "result": json.loads(row["result"]) if row["result"] else None}

    def add(self, req):
        key = req.request_id.hex
        with store.connect(write=True) as db:
            row = db.execute("SELECT operation,payload FROM jobs WHERE id=?", (key,)).fetchone()
            if row and (row["operation"] != req.operation or json.loads(row["payload"]) != req.payload):
                raise HTTPException(409, "请求编号已用于其他内容")
            if not row:
                db.execute("INSERT INTO jobs VALUES(?,?,?,'queued',NULL)",
                           (key, req.operation, store.encode(req.payload)))
        if not row:
            self.pool.submit(self.run, key)
        return self.lookup(key)

    def retry(self, key):
        with store.connect(write=True) as db:
            changed = db.execute("UPDATE jobs SET status='queued',result=NULL "
                                 "WHERE id=? AND status IN ('failed','pending')", (key,))
        if changed.rowcount:
            self.pool.submit(self.run, key)
        return self.lookup(key)

    def run(self, key):
        with store.connect(write=True) as db:
            if not db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='queued'", (key,)).rowcount:
                return
            row = db.execute("SELECT operation,payload FROM jobs WHERE id=?", (key,)).fetchone()
        try:
            result = self.execute(row["operation"], json.loads(row["payload"]), key)
            status = {"success": "completed", "pending": "pending"}.get(result["status"], "failed")
        except Exception as exc:
            print(f"[JOB] {key} {type(exc).__name__}")
            status, result = "failed", {"status": "error", "message": "任务执行失败，可重试"}
        with store.connect(write=True) as db:
            db.execute("UPDATE jobs SET status=?, result=? WHERE id=?", (status, store.encode(result), key))
