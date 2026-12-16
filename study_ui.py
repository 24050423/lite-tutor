"""Streamlit controls for course practice and background paper jobs."""
from uuid import uuid4

import streamlit as st

KINDS = {"choice": "单选题", "multiple": "多选题", "boolean": "判断题",
         "blank": "填空题", "calculation": "计算题", "written": "简答题"}
LEVELS = {"adaptive": "自适应", "easy": "基础", "medium": "中等", "hard": "挑战"}


def overview(stats, review, documents):
    records = stats["records"] if stats else []
    passed = sum(r.get("result") == "校验通过" for r in records)
    due = sum(t["due_now"] for t in review["tasks"]) if review and "tasks" in review else None
    errors = sum(m["progress"] != "已掌握" for m in stats["mistakes"]) if stats else None
    values = [("待复习", due) if review else ("资料", len(documents) if documents is not None else None),
              ("已完成练习", len(records) if stats else None),
              ("练习通过率", f"{passed / len(records):.0%}" if records else None),
              ("待巩固错题", errors)]
    cards = "".join(f"<div><span>{name}</span><strong>{value if value is not None else '—'}</strong></div>"
                    for name, value in values)
    st.markdown(f'<section class="study-metrics" aria-label="学习概况">{cards}</section>', unsafe_allow_html=True)


def answer_input(q):
    key = q["quiz_id"]
    kind, options = q.get("question_type"), q.get("options")
    if options:
        def label(letter):
            return f"{letter}. {options[letter]}"
        if kind == "multiple":
            return "".join(st.multiselect("选择所有正确选项", list(options), format_func=label,
                                          key=f"choice_{key}", placeholder="可选择多项"))
        return st.radio("选择一个答案", list(options), index=None, key=f"choice_{key}", format_func=label) or ""
    if kind in ("blank", "calculation"):
        return st.text_input("填入答案" if kind == "blank" else "计算结果（仅填数值）",
                             key=f"answer_{key}", max_chars=300)
    return st.text_area("你的回答", key=f"answer_{key}", height=120, max_chars=12000)


def chapter_editor(course, post, url):
    topics = {t["id"]: t["name"] for t in course["topics"]}
    groups = {title: [topics[i] for i in ids] for title, ids in course.get("chapters", {}).items()}
    prefix = "chap_" + course["id"]
    with st.expander("章节管理"):
        choice = st.selectbox("选择章节", [None, *groups], key=prefix,
                              format_func=lambda x: x or "新增章节")
        name = choice or st.text_input("新章节名称", key=prefix + "_name", max_chars=80).strip()
        selected = st.multiselect("章节知识点", list(topics.values()), default=groups.get(choice, []),
                                  key=f"{prefix}_{choice}_topics")
        if st.button("保存章节", key=prefix + "_save"):
            if not name or not selected or (not choice and name in groups):
                st.warning("请填写未使用的章节名称，至少选择一个知识点。")
                return
            payload = {"course_id": course["id"], "name": course["name"], "goal": course["goal"],
                       "topics": list(topics.values()), "sources": course["sources"],
                       "chapters": {**groups, name: selected}}
            result = post(url, "/courses", payload)
            if result["status"] == "success":
                st.rerun()
            st.error(result["message"])


def _start(state, operation, payload, post, url):
    request = {"operation": operation, "payload": payload, "request_id": uuid4().hex}
    state["request"] = request
    _send(state, post, url)


def _send(state, post, url):
    response = post(url, "/jobs", state["request"])
    if response.get("job_id"):
        state["job"] = response["job_id"]
        state.pop("request", None)
        st.rerun()
    st.error(response.get("message", "任务提交失败"))


@st.fragment(run_every=2)
def _poll(state, get, url):
    path = "/jobs/" + state["job"]
    task = get(url, path)
    if not task:
        st.warning("暂时无法获取任务状态，正在重新连接。")
        return
    status = task["status"]
    result = task.get("result") or {}
    if status in ("queued", "running"):
        action = "批改试卷" if state.get("paper") else "生成并核验试题"
        st.info("任务排队中" if status == "queued" else f"正在{action}，可切换其他页面。", icon=":material/schedule:")
        return
    state.pop("job")
    if status == "completed":
        state["result" if "earned" in result else "paper"] = result
    else:
        state["issue"] = (path, status, result)
    st.rerun()


def _builder(course, state, post, url, prefix):
    chapters = course.get("chapters", {})
    topics = {t["id"]: t["name"] for t in course["topics"]}
    left, right = st.columns(2)
    chapter = left.selectbox("章节", [None, *chapters], format_func=lambda x: x or "全部章节",
                             key=prefix + "_chapter")
    difficulty = right.selectbox("难度", list(LEVELS), format_func=LEVELS.get, key=prefix + "_level")
    scope = chapters.get(chapter, list(topics))
    selected = st.multiselect("限定知识点", scope, format_func=topics.get, placeholder="按复习优先级自动分配",
                              key=f"{prefix}_{chapter}_scope")
    st.markdown("**试卷结构**")
    st.caption("每卷 1–30 题。资料题需逐题核验，建议先从短卷开始。")
    items = []
    for kind, label in KINDS.items():
        left, right = st.columns(2)
        count = left.number_input(f"{label}数量", 0, 30, 1 if kind in ("choice", "written") else 0,
                                  key=f"{prefix}_{kind}_count")
        points = right.number_input(f"{label}每题分值", 1, 100, 10, key=f"{prefix}_{kind}_points")
        items.extend([{"question_type": kind, "points": points, "difficulty": difficulty}] * count)
    total = sum(i["points"] for i in items)
    if not 1 <= len(items) <= 30:
        st.warning("请将题量调整到 1–30 题。")
    if st.button(f"生成试卷 · {len(items)} 题 / {total} 分", key=prefix + "_create", type="primary",
                 disabled=not 1 <= len(items) <= 30):
        _start(state, "paper", {"course_id": course["id"], "chapter": chapter,
                                "topic_ids": selected, "items": items}, post, url)


def paper_panel(course, url, get, post, render_grade, citations):
    if not course:
        st.info("先在顶部选择课程，或前往复习计划创建课程。")
        return
    sid = st.session_state.session_id
    prefix = f"paper_{sid}_{course['id']}"
    state = st.session_state.setdefault(prefix, {})
    if "job" in state:
        _poll(state, get, url)
        return
    if "request" in state:
        st.warning("未收到任务确认。重新发送会沿用原请求编号。")
        if st.button("重新发送", key=prefix + "_send"):
            _send(state, post, url)
        if st.button("返回", key=prefix + "_back"):
            state.pop("request")
            st.rerun()
        return
    if "issue" in state:
        path, status, issue = state["issue"]
        st.warning(issue.get("message") or ("部分题目待评分，已判成绩会保留。" if status == "pending" else "请检查作答。"))
        for i, row in enumerate(issue.get("items", []), 1):
            if row.get("message"):
                st.write(f"第 {i} 题 · {row['message']}")
        if st.button("重试任务", key=prefix + "_retry"):
            response = post(url, path + "/retry", {})
            if response.get("job_id"):
                state["job"] = response["job_id"]
                state.pop("issue")
                st.rerun()
            st.error(response["message"])
        if st.button("返回调整", key=prefix + "_adjust"):
            state.pop("issue")
            st.rerun()
        return
    if "paper" not in state:
        _builder(course, state, post, url, prefix)
        return
    paper = state["paper"]
    st.caption(f"{paper['chapter'] or course['name']} · {len(paper['items'])} 题 · 满分 {paper['total_points']}")
    result = state.get("result")
    if result:
        st.metric("本次得分", f"{result['earned']:g} / {result['total_points']}")
    else:
        st.caption("未交卷的答案仅保存在当前页面会话中，请勿刷新或关闭页面。")
    answers = {}
    for i, q in enumerate(paper["items"], 1):
        key = q["quiz_id"]
        with st.container(border=True):
            st.caption(f"第 {i} 题 · {KINDS[q['question_type']]} · {q['topic']} · {q['points']} 分")
            st.markdown(q["quiz"])
            citations(q.get("citations", []))
            if result:
                row = result["items"][i - 1]
                for letter, option in q.get("options", {}).items():
                    st.write(f"{letter}. {option}")
                st.write("你的回答", row["answer"])
                st.write(f"得分 {row['earned']:g} / {row['points']}")
                render_grade(row)
            else:
                widget = ("choice_" if q.get("options") else "answer_") + key
                if widget not in st.session_state and key in state.get("answers", {}):
                    value = state["answers"][key]
                    if q.get("question_type") == "multiple":
                        value = list(value)
                    st.session_state[widget] = value if value or not q.get("options") else None
                answers[key] = answer_input(q).strip()
    if not result:
        state["answers"] = answers
        count = sum(bool(a) for a in answers.values())
        st.progress(count / len(answers), text=f"已答 {count} / {len(answers)} 题")
        if st.button("提交整卷", key=prefix + "_submit", type="primary", disabled=count < len(answers)):
            _start(state, "submit", {"session_id": sid, "paper_id": paper["paper_id"],
                                     "answers": answers}, post, url)
    if result or st.checkbox("放弃当前试卷", key=prefix + "_discard"):
        if st.button("重新组卷", key=prefix + "_reset"):
            state.clear()
            st.rerun()
