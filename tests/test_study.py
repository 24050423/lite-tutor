import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import requests

from test_references import APP_PATH, LocalAPITest, pdf_bytes


RUBRIC = [
    {"keyword": "stack", "expected": "The newest entry leaves first."},
    {"keyword": "recursion", "expected": "Each pending call stores its own state."},
]


def model_reply(value):
    body = {"choices": [{"message": {"content": json.dumps(value)}}]}
    return SimpleNamespace(json=lambda: body, raise_for_status=lambda: None)


def verified(quote):
    return model_reply({"supported": True, "citations": [{"index": 0, "quote": quote}]})


def verdict(result):
    return model_reply({"verdicts": [{"question_id": key, "result": result,
                                      "confidence": 0.95, "feedback": "checked"} for key in ("r1", "r2")]})


class StudyTests(LocalAPITest):
    def create_course(self, name, sources=()):
        result = self.http.post("/courses", json={"name": name, "goal": "Understand stack-based calls",
                                                  "topics": ["stack", "pointers"], "sources": list(sources)}).json()
        self.assertEqual(result["status"], "success", result)
        return result["course"]

    def quiz(self, **payload):
        response = self.http.post("/quiz", json=payload).json()
        self.assertEqual(response["status"], "success", response)
        return response

    def grade(self, quiz, answer, session_id="session"):
        result = self.http.post("/grade", json={"quiz_id": quiz["quiz_id"], "answer": answer,
                                               "session_id": session_id}).json()
        self.assertEqual(result["status"], "success", result)
        return result

    def test_deeptutor_reading_choice_keeps_key_private_and_verifies_evidence(self):
        self.upload("cards.pdf", pdf_bytes("Stack stores the newest call at the top."))
        choices = ["Newest call", "Largest number", "Oldest call", "First input"]
        response = {"questions": [
            {"prompt": f"Which call does the stack store at the top in exercise {number}?",
             "choices": choices, "correct_choice_index": 0, "evidence": "newest call at the top"}
            for number in (1, 2, 3)
        ]}
        options = {"question": "stack", "source": "cards.pdf", "question_type": "auto"}
        with patch.object(self.server.httpx, "post", side_effect=[
                model_reply(response), verified("newest call"), model_reply(response), verified("newest call")]):
            first = self.quiz(**options)
            variant = self.quiz(retry_quiz_id=first["quiz_id"], question_type="auto")
        self.assertEqual(first["generation_method"], "deeptutor_reading")
        self.assertEqual(first["citations"][0]["source"], "cards.pdf")
        self.assertEqual(first["options"]["A"], choices[0])
        self.assertNotIn("correct_option", first)
        self.assertNotIn("rubric", first)
        self.assertNotEqual(first["quiz"], variant["quiz"])
        with patch.object(self.server.httpx, "post") as model:
            self.assertEqual(self.grade(first, "A")["score"], 100)
            self.assertEqual(self.grade(variant, "B")["score"], 0)
            model.assert_not_called()
        for item in response["questions"]:
            item["evidence"] = "this phrase does not occur in the published source"
        written = {"quiz": "Explain what a stack does.", "rubric": RUBRIC}
        with patch.object(self.server.httpx, "post", side_effect=[model_reply(response), model_reply(written), verified("newest call")]):
            fallback = self.quiz(**options)
        self.assertNotIn("options", fallback)
        self.assertEqual(fallback["generation_method"], "model")

    def test_low_confidence_assessment_does_not_save_a_grade(self):
        with patch.object(self.server.httpx, "post", return_value=model_reply({"quiz": "Explain stack.", "rubric": RUBRIC})):
            quiz = self.quiz(question="stack")
        verdicts = [{"question_id": item, "confidence": 0.5, "result": "partial", "feedback": "Please clarify."}
                    for item in ("r1", "r2")]
        with patch.object(self.server.httpx, "post", return_value=model_reply({"verdicts": verdicts})):
            response = self.http.post("/grade", json={"quiz_id": quiz["quiz_id"], "answer": "stack"}).json()
        self.assertEqual(response["status"], "error")
        records = self.http.get("/learning_stats").json()["records"]
        self.assertEqual(records, [])

    def test_course_references_variant_and_rubric(self):
        for name, marker in (("a.pdf", "Alpha"), ("b.pdf", "Beta"), ("outside.pdf", "Outside")):
            self.upload(name, pdf_bytes(f"{marker} stack and call frames."))
        course = self.create_course("Data structures", ["a.pdf", "b.pdf"])
        other = self.create_course("Systems", ["outside.pdf"])
        topic = course["topics"][0]
        self.assertNotEqual(topic["id"], other["topics"][0]["id"])
        options = {"course_id": course["id"], "topic_id": topic["id"], "n_results": 4}
        forbidden = self.http.post("/quiz", json={**options, "source": "outside.pdf"}).json()
        self.assertEqual(forbidden["status"], "error")

        generated = {"quiz": "Explain call stack entries.", "rubric": RUBRIC, "reference_numbers": [1, 999, True]}
        with patch.object(self.server.httpx, "post", side_effect=[
                model_reply(generated), verified("stack and call frames"),
                model_reply({**generated, "quiz": "Give a call frame example."}), verified("stack and call frames")]):
            first = self.quiz(**options)
            self.assertEqual({ref["source"] for ref in first["references"]}, {"a.pdf", "b.pdf"})
            self.assertEqual([ref["number"] for ref in first["citations"]], [1])
            variant = self.quiz(retry_quiz_id=first["quiz_id"])
        self.assertEqual(variant["retry_of"], first["quiz_id"])
        self.assertEqual(variant["topic_id"], topic["id"])
        self.assertNotEqual(variant["quiz"], first["quiz"])
        self.assertEqual(variant["generation_method"], "model")

        partial = {"verdicts": [{"question_id": "r2", "result": "incorrect", "confidence": 0.95, "feedback": "No call state.", "error_type": "deviation"},
                                {"question_id": "r1", "result": "partial", "confidence": 0.95, "feedback": "Order unspecified."}]}
        with patch.object(self.server.httpx, "post", return_value=model_reply(partial)):
            score = self.grade(first, "Entries are removed")
        self.assertEqual(score["score"], 25)
        self.assertEqual(score["error_type"], "deviation")
        self.assertEqual([item["status"] for item in score["items"]], ["partial", "missed"])
        self.assertEqual(score["grading_method"], "semantic")
        report = self.http.get("/learning_stats", params={"course_id": course["id"]}).json()
        self.assertEqual(report["topics"][0]["id"], topic["id"])
        self.assertEqual(report["records"][0]["citations"], first["citations"])
        self.assertEqual(self.http.get("/learning_stats", params={"course_id": other["id"]}).json()["records"], [])

    def test_keyword_timeout_and_duplicate_submission(self):
        with patch.object(self.server.httpx, "post", return_value=model_reply({"quiz": "Explain stack.", "rubric": RUBRIC})):
            quiz = self.quiz(question="stack")
        answer = "A stack is not used for recursion."
        payload = {"quiz_id": quiz["quiz_id"], "answer": answer, "session_id": "session"}
        with patch.object(self.server.httpx, "post", side_effect=self.server.httpx.ReadTimeout("simulated")):
            self.assertEqual(self.http.post("/grade", json=payload).json()["status"], "pending")
        self.assertNotIn("rubric", quiz)
        self.assertNotIn("keywords", quiz)
        stats = self.http.get("/learning_stats?session_id=session").json()
        self.assertEqual(stats["pending"][0]["answer"], answer)
        self.assertEqual(stats["records"], [])
        self.assertEqual(stats["mistakes"], [])
        with patch.object(self.server.httpx, "post", return_value=verdict("incorrect")), \
             ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.grade(quiz, answer), range(2)))
        self.assertEqual(sorted(item["duplicate"] for item in results), [False, True])
        self.assertTrue(all(item["score"] == 0 for item in results))
        self.assertEqual(len(self.server.store.attempts(session="session")), 1)
        self.assertFalse(self.server.store.attempts(session="session")[0].get("pending"))

    def test_verified_source_history_and_conflicting_key(self):
        source = "The stack removes the newest item first."
        cards = [{"prompt": f"Which item does a stack remove first in case {i}?",
                  "choices": ["Newest item", "Oldest item", "Largest item", "Smallest item"],
                  "correct_choice_index": 1, "evidence": "removes the newest item first"} for i in range(3)]
        args = {"question": "stack", "context": source, "question_type": "auto"}
        with patch.object(self.server.httpx, "post", side_effect=[
                model_reply({"questions": cards}), model_reply({"supported": False})]):
            self.assertEqual(self.http.post("/quiz", json=args).json()["status"], "error")
        for card in cards:
            card["correct_choice_index"] = 0
        with patch.object(self.server.httpx, "post", side_effect=[
                model_reply({"questions": cards}), verified("newest item")] * 3):
            first = self.quiz(**args)
            self.grade(first, "B")
            second = self.quiz(retry_quiz_id=first["quiz_id"])
            third = self.quiz(retry_quiz_id=second["quiz_id"])
            self.assertEqual(len({first["quiz"], second["quiz"], third["quiz"]}), 3)
            self.assertEqual(third["context"], source)
        self.grade(second, "A")
        wrong = self.http.get("/learning_stats?session_id=session").json()["mistakes"][0]
        self.assertEqual(wrong["options"]["B"], "Oldest item")
        self.assertEqual(wrong["progress"], "初步掌握")
        self.assertEqual(wrong["evidence"], ["newest item"])
        self.assertFalse(self.server.repeated("x > 0", ["x < 0"]))

    def test_tutor_bound_question_and_preview(self):
        def tutor(text):
            return self.http.post("/tutor", json={"session_id": "session", "user_input": text}).json()
        tutor("stack")
        tutor("help")
        with patch.object(self.server.httpx, "post", side_effect=[
                model_reply({"quiz": "Explain stack order.", "rubric": RUBRIC}), verdict("correct")]):
            q = tutor("continue")
            result = tutor("Newest first")
        self.assertEqual(q["quiz_id"], result["quiz_id"])
        self.assertEqual(self.server.store.attempts(session="session")[0]["question"], q["quiz"])
        self.assertEqual(tutor("queue")["stage"], "diagnose")
        preview = self.http.post("/grade", json={"answer": "stack", "keywords": ["stack", "call"],
                                                "min_hit": 2}).json()
        self.assertFalse(preview["min_hit_met"])
        self.assertEqual(self.server.store.attempts(session="default"), [])

    def test_quote_retry_rejects_unverifiable_quiz(self):
        question = model_reply({"quiz": "Explain the stack.", "rubric": RUBRIC})
        with patch.object(self.server.httpx, "post", side_effect=[
                question, verified("absent"), verified("not in passage")]) as model:
            result = self.http.post("/quiz", json={"question": "stack", "context": "Stack uses LIFO."}).json()
        self.assertEqual(result["status"], "error")
        self.assertEqual(model.call_count, 3)
        with self.server.store.connect() as db:
            self.assertEqual(self.server.store.objects(db, "quizzes"), {})

    def test_pending_course_retry_and_clarification(self):
        course = self.create_course("Course")
        path = f"/courses/{course['id']}/review"
        tasks = self.http.get(path).json()["tasks"]
        with patch.object(self.server.httpx, "post", return_value=model_reply({"quiz": "Stack order?", "rubric": RUBRIC})):
            quiz = self.quiz(course_id=course["id"], topic_id=course["topics"][0]["id"])
        payload = {"quiz_id": quiz["quiz_id"], "answer": "stack recursion", "session_id": "session"}
        with patch.object(self.server.httpx, "post", return_value=model_reply({"verdicts": []})):
            self.assertEqual(self.http.post("/grade", json=payload).json()["status"], "pending")
        self.assertEqual(self.http.get(path).json()["tasks"], tasks)
        self.assertEqual(self.http.post("/grade", json={**payload, "answer": "changed"}).json()["status"], "error")
        low = model_reply({"verdicts": [{"question_id": key, "result": "ungraded", "confidence": 0.2,
                                        "feedback": "clarify"} for key in ("r1", "r2")]})
        with patch.object(self.server.httpx, "post", return_value=low):
            self.assertEqual(self.http.post("/grade", json=payload).json()["status"], "error")
        with patch.object(self.server.httpx, "post", return_value=verdict("correct")):
            self.assertEqual(self.grade(quiz, "Last in first out, each call stores state.")["score"], 100)
        report = self.http.get("/learning_stats", params={"course_id": course["id"]}).json()
        self.assertEqual(report["pending"], [])
        self.assertEqual(len(report["records"]), 1)

    def test_spaced_mistake_progress(self):
        from study import mistakes
        records = [{"quiz_id": str(i), "chain_id": "0", "timestamp": f"2026-01-0{day}T12:00:00",
                    "result": "校验通过" if passed else "校验未通过"}
                   for i, (day, passed) in enumerate([(1, False), (1, True), (2, True), (4, True), (5, False)])]
        self.assertEqual([mistakes(records[:n])[0]["progress"] for n in range(1, 6)],
                         ["待复习", "初步掌握", "初步掌握", "已掌握", "待复习"])

    def test_review_state_and_legacy_after_reload(self):
        course = self.create_course("Operating systems")
        primary, secondary = course["topics"]
        path = f"/courses/{course['id']}/review"
        self.assertEqual(sum(task["due_now"] for task in self.http.get(path).json()["tasks"]), 2)
        result = self.http.post(path, json={"topic_id": secondary["id"], "action": "snooze"}).json()
        self.assertEqual(result["status"], "success")
        answer = {"quiz": "Explain newest-first behavior.", "rubric": RUBRIC}
        with patch.object(self.server.httpx, "post", return_value=model_reply(answer)):
            first = self.quiz(course_id=course["id"], topic_id=primary["id"])
            self.assertEqual(first["source_type"], "general")
        with patch.object(self.server.httpx, "post", return_value=verdict("incorrect")):
            self.assertEqual(self.grade(first, "unrelated")["score"], 0)
        tasks = self.http.get(path).json()["tasks"]
        self.assertEqual(tasks[0]["reason"], "上次练习未通过，安排短间隔复习")
        self.assertFalse(tasks[1]["due_now"])
        self.assertEqual(tasks[1]["reason"], "已稍后复习")

        changed = self.http.post("/courses", json={"course_id": course["id"], "name": course["name"],
                                                   "topics": ["stack", "pointers", "queues"]}).json()["course"]
        self.assertEqual(changed["topics"][0]["id"], primary["id"])
        with patch.object(self.server.httpx, "post", return_value=model_reply({**answer, "quiz": "Give a stack example."})):
            retry = self.quiz(retry_quiz_id=first["quiz_id"])
        with patch.object(self.server.httpx, "post", return_value=model_reply({
                "verdicts": [{"question_id": "r1", "result": "correct", "confidence": 0.95, "feedback": "Newest first."},
                             {"question_id": "r2", "result": "correct", "confidence": 0.95, "feedback": "Explains separate state."}]})):
            full = self.grade(retry, "The last entry is removed first and each call has its own saved state.")
        self.assertEqual(full["score"], 100)
        self.assertEqual(full["grading_method"], "semantic")
        natural = next(item for item in self.http.get(path).json()["tasks"] if item["id"] == primary["id"])
        self.assertFalse(natural["due_now"])
        self.assertEqual(natural["reason"], "上次练习通过，间隔 3 天复习")
        self.assertEqual(self.http.post(path, json={"topic_id": primary["id"], "action": "done"}).json()["status"], "success")
        legacy = {"question": "Legacy question", "result": "校验未通过", "keywords": ["old"], "hits": []}
        with self.server.store.connect(write=True) as db:
            self.server.store._insert(db, "legacy-session", legacy)
        tasks = {item["id"]: item for item in self.http.get(path).json()["tasks"]}
        self.assertEqual(tasks[primary["id"]]["reason"], "已手动完成本次复习")
        self.assertEqual(tasks[primary["id"]]["total"], 2)
        self.assertEqual(tasks[primary["id"]]["passed"], 1)
        report = self.http.get("/learning_stats", params={"session_id": "legacy-session"}).json()
        self.assertEqual(report["records"], [legacy])
        self.assertEqual(report["topics"], [])

    def test_paper_ui_chapter_to_score(self):
        from streamlit.testing.v1 import AppTest

        course = self.create_course("Algorithms")
        path = shutil.copyfile(APP_PATH, Path.cwd() / "app.py")
        Path("local_secrets.py").write_text('DEEPSEEK_API_KEY = ""\n', encoding="utf-8")

        def request(url, *, json=None, **kwargs):
            path = urlsplit(url).path
            response = self.http.get(path, params=kwargs.get("params")) if json is None else self.http.post(path, json=json)
            return SimpleNamespace(ok=response.is_success, json=response.json)

        question = {"quiz": "Which are linear?", "options": ["Stack", "Graph", "Queue", "Tree"],
                    "answer": "AC", "explanation": "Both have a sequential order."}
        with patch.object(requests, "get", side_effect=request), patch.object(requests, "post", side_effect=request), \
             patch.object(self.server.httpx, "post", return_value=model_reply(question)):
            app = AppTest.from_file(str(path), default_timeout=12).run()
            app.selectbox(key="study_course").select(course["id"]).run()
            chapter = "chap_" + course["id"]
            app.text_input(key=chapter + "_name").set_value("Linear")
            app.multiselect(key=chapter + "_None_topics").select("stack")
            app.button(key=chapter + "_save").click().run()
            self.assertFalse(app.exception)
            prefix = f"paper_{app.session_state.session_id}_{course['id']}"
            app.selectbox(key=prefix + "_chapter").select("Linear").run()
            for kind, count in (("choice", 0), ("written", 0), ("multiple", 1)):
                app.number_input(key=prefix + "_" + kind + "_count").set_value(count)
            app.run()
            app.button(key=prefix + "_create").click().run()
            for _ in range(6):
                if "paper" in app.session_state[prefix]:
                    break
                app.run()
            self.assertFalse(app.exception)
            paper = app.session_state[prefix]["paper"]
            self.assertEqual(paper["chapter"], "Linear")
            item = paper["items"][0]
            self.assertEqual(item["topic"], "stack")
            app.multiselect(key="choice_" + item["quiz_id"]).set_value(["A", "C"]).run()
            app.button(key=prefix + "_submit").click().run()
            for _ in range(6):
                if "result" in app.session_state[prefix]:
                    break
                app.run()
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state[prefix]["result"]["earned"], 10)

    def test_review_ui_enters_quiz_and_wrong_answer_retries(self):
        from streamlit.testing.v1 import AppTest

        course = self.create_course("UI course")
        topic = course["topics"][0]

        def get(url, **options):
            response = self.http.get(urlsplit(url).path, params=options.get("params"))
            return SimpleNamespace(ok=response.is_success, json=response.json)

        def post(url, *, json, **options):
            response = self.http.post(urlsplit(url).path, json=json)
            return SimpleNamespace(ok=response.is_success, json=response.json)

        path = shutil.copyfile(APP_PATH, Path.cwd() / "app.py")
        Path("local_secrets.py").write_text('DEEPSEEK_API_KEY = ""\n', encoding="utf-8")
        responses = [model_reply({"quiz": "What happens first?", "rubric": RUBRIC}),
                     verdict("incorrect"),
                     model_reply({"quiz": "How does the newest call return?", "rubric": RUBRIC})]
        with patch.object(requests, "get", side_effect=get), patch.object(requests, "post", side_effect=post), \
             patch.object(self.server.httpx, "post", side_effect=responses):
            app = AppTest.from_file(str(path)).run()
            app.selectbox(key="study_course").select(course["id"]).run()
            self.assertFalse(app.exception)
            app.button(key=f"plan_practice_{topic['id']}").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state.study_tab, "测验")
            first = app.session_state.active_practice
            self.assertEqual(first["topic_id"], topic["id"])
            app.text_area(key=f"answer_{first['quiz_id']}").set_value("unknown")
            next(button for button in app.button if button.label == "提交答案").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.session_state.practice_grade["score"], 0)
            app.button(key="retry_1").click().run()
            self.assertFalse(app.exception)
            retry = app.session_state.active_practice
            self.assertEqual(retry["topic_id"], topic["id"])
            self.assertEqual(retry["retry_of"], first["quiz_id"])
