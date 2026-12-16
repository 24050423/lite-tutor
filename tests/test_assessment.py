import json
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import learning_jobs
import learning_store as store
import study
from test_references import LocalAPITest
from test_study import RUBRIC, model_reply, verdict


class AssessmentTests(LocalAPITest):
    def course(self):
        return self.http.post("/courses", json={
            "name": "数据结构", "topics": ["栈", "队列", "图"],
            "chapters": {"线性表": ["栈", "队列"]}}).json()["course"]

    def test_six_kinds_scoped_paper(self):
        course = self.course()
        kinds = ["choice", "multiple", "boolean", "blank", "calculation", "written"]
        plan = {"course_id": course["id"], "chapter": "线性表",
                "items": [{"question_type": k, "points": i + 1, "difficulty": "hard"}
                          for i, k in enumerate(kinds)]}
        with patch.object(self.server.httpx, "post") as model:
            outside = {**plan, "topic_ids": [course["topics"][2]["id"]]}
            self.assertEqual(self.http.post("/papers", json=outside).json()["status"], "error")
            model.assert_not_called()
        options = ["第一", "第二", "第三", "第四"]
        answers = ["A", "AC", "正确", "后进先出", "0.30"]
        replies = [model_reply({"quiz": f"题目{i}" + (" ____" if i == 3 else ""),
                                "options": options if i < 2 else [], "answer": ans,
                                "explanation": "讲解", "aliases": ["LIFO"] if i == 3 else []})
                   for i, ans in enumerate(answers)]
        replies.append(model_reply({"quiz": "Explain call stack.", "rubric": RUBRIC}))
        with patch.object(self.server.httpx, "post", side_effect=replies):
            paper = self.http.post("/papers", json=plan).json()
        self.assertEqual(paper["status"], "success", paper)
        path = "/papers/" + paper["paper_id"]
        self.assertEqual(self.http.get(path).json(), paper)
        self.assertEqual([q["question_type"] for q in paper["items"]], kinds)
        self.assertEqual({q["topic_id"] for q in paper["items"]}, set(course["chapters"]["线性表"]))
        for q in paper["items"]:
            self.assertFalse({"accepted", "solution", "rubric", "correct_option"} & q.keys())
            self.assertEqual(q["difficulty"], "hard")
        keys = [q["quiz_id"] for q in paper["items"]]
        data = {"answers": dict(zip(keys, ["B", "C，A", "正确", "LIFO", "NaN", "free"]))}
        submit = lambda: self.http.post(path + "/submit", json=data).json()
        self.assertEqual(submit()["status"], "error")
        self.assertEqual(store.attempts(session="default"), [])
        data["answers"][keys[4]] = "3e-1"
        with patch.object(self.server.httpx, "post", return_value=verdict("correct")) as model:
            result = submit()
            self.assertEqual(result["earned"], 20)
            self.assertEqual(result["total_points"], 21)
            self.assertEqual([q["earned"] for q in result["items"]], [0, 2, 3, 4, 5, 6])
            self.assertEqual(submit()["earned"], 20)
            self.assertEqual(model.call_count, 1)
        self.assertEqual(len(store.attempts(session="default")), 6)

    def test_atomic_paper_failure(self):
        course = self.course()
        plan = {"course_id": course["id"], "items": [{"question_type": "boolean"}] * 2}
        valid = model_reply({"quiz": "栈是线性结构", "answer": "正确", "explanation": "线性表"})
        with patch.object(self.server.httpx, "post", side_effect=[valid, model_reply({})]):
            self.assertEqual(self.http.post("/papers", json=plan).json()["status"], "error")
        with store.connect() as conn:
            self.assertFalse(store.objects(conn, "quizzes"))
            self.assertFalse(store.objects(conn, "papers"))

    def test_job_api_and_duplicate(self):
        payload = {"question_type": "calculation", "question": "加法"}
        req = {"request_id": str(uuid.uuid4()), "operation": "quiz", "payload": payload}
        with patch.object(self.server.httpx, "post", return_value=model_reply({
                "quiz": "1+1", "answer": "2", "explanation": "相加"})) as model:
            response = self.http.post("/jobs", json=req)
            self.assertEqual(response.status_code, 202)
            key = response.json()["job_id"]
            self.assertEqual(self.http.post("/jobs", json=req).json()["job_id"], key)
            for _ in range(100):
                status = self.http.get("/jobs/" + key).json()
                if status["status"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual(status["status"], "completed", status)
            self.assertNotIn("accepted", status["result"])
            self.assertEqual(model.call_count, 1)
            self.assertEqual(self.http.post("/jobs", json={**req, "payload": {}}).status_code, 409)

    def test_recover_quiz_after_publish_and_grade_after_commit(self):
        key = uuid.uuid4().hex
        payload = {"question": "stack"}
        with patch.object(self.server.httpx, "post", return_value=model_reply({"quiz": "LIFO?", "rubric": RUBRIC})):
            issued = self.server._execute_job("quiz", payload, key)
        answer = {"quiz_id": issued["quiz_id"], "answer": "stack"}
        with patch.object(self.server.httpx, "post", return_value=verdict("correct")):
            self.server._execute_job("grade", answer, "x")
        with store.connect(write=True) as db:
            db.executemany("INSERT INTO jobs VALUES(?,?,?,'running',NULL)",
                           [(key, "quiz", store.encode(payload)), ("x", "grade", store.encode(answer))])
        queue = learning_jobs.Queue(self.server._execute_job)
        with patch.object(self.server.httpx, "post") as model:
            queue.start()
            for _ in range(100):
                if all(queue.lookup(k)["status"] == "completed" for k in (key, "x")):
                    break
                time.sleep(0.02)
            queue.close()
            model.assert_not_called()
        self.assertEqual(queue.lookup(key)["result"]["quiz_id"], issued["quiz_id"])
        self.assertTrue(queue.lookup("x")["result"]["duplicate"])
        self.assertEqual(len(store.attempts(session="default")), 1)
        self.assertEqual(self.http.delete("/session/default").json()["records_removed"], 1)
        self.assertEqual(self.http.get("/jobs/x").status_code, 404)

    def test_pending_job_retry(self):
        with patch.object(self.server.httpx, "post", return_value=model_reply({"quiz": "Why?", "rubric": RUBRIC})):
            quiz = self.http.post("/quiz", json={"question": "stack"}).json()
        payload = {"quiz_id": quiz["quiz_id"], "answer": "stack"}
        with patch.object(self.server.httpx, "post", side_effect=[
                self.server.httpx.ReadTimeout("test"), verdict("correct")]):
            key = self.http.post("/jobs", json={"operation": "grade", "payload": payload}).json()["job_id"]
            for target in ("pending", "completed"):
                if target == "completed":
                    self.http.post(f"/jobs/{key}/retry")
                for _ in range(100):
                    job = self.http.get(f"/jobs/{key}").json()
                    if job["status"] == target:
                        break
                    time.sleep(0.02)
                self.assertEqual(job["status"], target)
        self.assertEqual(job["result"]["score"], 100)
        self.assertEqual(len(store.attempts(session="default")), 1)

    def test_json_migration_and_rollback(self):
        root = Path.cwd()
        source = {"courses": {}, "quizzes": {"q": {"citations": [{"page": 8}]}}, "review": {}}
        answers = {"a": [{"quiz_id": "q", "score": 90, "citations": [{"page": 8}]}]}
        study.write_json(root / "study_db.json", source)
        path = root / "learning_db.json"
        path.write_text("{", encoding="utf8")
        with patch.object(store, "DB", root / "migration.sqlite3"):
            with self.assertRaises(json.JSONDecodeError), store.connect():
                pass
            study.write_json(path, answers)
            with store.connect() as conn:
                self.assertEqual(store.sessions(conn), answers)
                self.assertEqual(store.snapshot(conn), source)
            folder = root / "export"
            store.export(folder)
            self.assertEqual(json.loads((folder / "learning_db.json").read_text()), answers)
            self.assertEqual(study.read_study(folder / "study_db.json"), source)
            self.assertEqual(json.loads(path.read_text()), answers)


class PolicyTests(TestCase):
    def test_four_ratings_and_decay(self):
        now = datetime(2026, 12, 1)
        records = [{"timestamp": now.isoformat(), "difficulty": level, "score": score}
                   for level, score in [("easy", 30), ("medium", 80), ("medium", 100), ("hard", 100)]]
        self.assertEqual([study.rating_for(r) for r in records], ["again", "hard", "good", "easy"])
        self.assertEqual(study.recommendation(records[-1:], now)["mastery"], 50)
        self.assertEqual(study.recommendation(records[1:], now)["difficulty"], "hard")
        self.assertEqual(study.recommendation(records[1:], now + timedelta(days=30))["difficulty"], "easy")

    def test_concurrent_unique_attempts(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(store, "DB", Path(folder) / "db"):
            with patch.object(study, "read_study", return_value={"courses": {}, "quizzes": {}, "review": {}}):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    rows = list(pool.map(lambda i: store.save_attempt("s", {"quiz_id": "same", "answer": str(i)}),
                                         range(12)))
            self.assertEqual(rows.count(None), 1)
            self.assertEqual(len(store.attempts(session="s")), 1)
