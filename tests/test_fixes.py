"""六个修复点的端到端场景测试。

每个用例使用独立的 PreviewService，避免与契约测试的模块级服务串状态。
覆盖：状态机、刷新复用、失败可重试、分页优先、回调文档标识、真实阶段进度，
以及全链路 9 个入口的基本契约。
"""

import pytest

from fullstack.docpreview import (
    PreviewService,
    TaskState,
    TaskEvent,
    InvalidTransition,
    StaleCallback,
    dpv_task_fsm,
    dpv_task_reuse,
    dpv_retry_visible,
    dpv_page_first,
    dpv_callback_docid,
    dpv_stage_progress,
    load_docpreview,
    build_docpreview,
    render_docpreview,
    validate_docpreview,
    metrics_docpreview,
    audit_docpreview,
    fallback_docpreview,
    determinism_docpreview,
    replay_docpreview,
)


# ----- 修复点 1：状态按任务状态机 -----------------------------------------


def test_fsm_allowed_events_and_legal_transition():
    # 契约路径：只传状态，返回允许的事件
    events = dpv_task_fsm(TaskState.PENDING)
    assert "START" in events and "FAIL" in events

    # 合法迁移
    assert dpv_task_fsm(TaskState.PENDING, TaskEvent.START) == "CONVERTING"
    assert dpv_task_fsm(TaskState.CONVERTING, TaskEvent.FIRST_PAGE) == "PARTIAL_READY"
    assert dpv_task_fsm(TaskState.PARTIAL_READY, TaskEvent.COMPLETE) == "READY"
    assert dpv_task_fsm(TaskState.FAILED, TaskEvent.RETRY) == "PENDING"


def test_fsm_rejects_illegal_transition():
    # READY 不能直接 FAIL；FAILED 不能直接 COMPLETE
    with pytest.raises(InvalidTransition):
        dpv_task_fsm(TaskState.READY, TaskEvent.FAIL)
    with pytest.raises(InvalidTransition):
        dpv_task_fsm(TaskState.FAILED, TaskEvent.COMPLETE)


def test_fsm_drives_real_task_to_ready():
    svc = PreviewService()
    task = svc.get_or_create_task("d1")
    assert task.state == TaskState.PENDING
    svc.transition(task, TaskEvent.START)
    svc.transition(task, TaskEvent.FIRST_PAGE)
    assert task.state == TaskState.PARTIAL_READY
    svc.transition(task, TaskEvent.COMPLETE)
    assert task.state == TaskState.READY
    # 每次迁移都进审计日志，页面状态与任务状态不再脱节
    assert [e["to"] for e in svc.audit_log() if e["event"] != "CREATE"] == [
        "CONVERTING",
        "PARTIAL_READY",
        "READY",
    ]


# ----- 修复点 2：刷新按任务复用 -------------------------------------------


def test_refresh_reuses_same_task_no_duplicate_conversion():
    svc = PreviewService()
    first = dpv_task_reuse("doc-42", svc)
    second = dpv_task_reuse("doc-42", svc)
    third = dpv_task_reuse("doc-42", svc)

    assert first["task"]["task_id"] == second["task"]["task_id"] == third["task"]["task_id"]
    assert first["reused"] is False
    assert second["reused"] is True and third["reused"] is True

    metrics = svc.metrics()
    assert metrics["created"] == 1
    assert metrics["requests"] == 3
    assert metrics["reused"] == 2


def test_different_docs_get_different_tasks():
    svc = PreviewService()
    a = dpv_task_reuse("a", svc)["task"]["task_id"]
    b = dpv_task_reuse("b", svc)["task"]["task_id"]
    assert a != b
    assert svc.metrics()["created"] == 2


# ----- 修复点 3：失败按可重试 ---------------------------------------------


def test_failure_shows_retry_button_and_retry_revives_task():
    svc = PreviewService()
    view = dpv_retry_visible("doc-fail", svc, fail_after=2)

    assert view["task"]["state"] == "FAILED"
    assert view["retry"]["visible"] is True
    assert view["retry"]["retryable"] is True
    assert view["retry"]["action"] == "retry"

    revived = svc.retry_task("doc-fail")
    assert revived.state == TaskState.PENDING
    assert revived.attempt == 2  # 新尝试，旧任务对象复用
    assert revived.error_code is None


def test_render_failed_state_contains_retry_button_not_spinner():
    svc = PreviewService()
    svc.load_page("doc-x", page_no=1, fail_after=1)
    html = render_docpreview("doc-x", 1, svc)
    assert 'data-action="retry"' in html
    assert "spinner" not in html


# ----- 修复点 4：加载按分页优先 -------------------------------------------


def test_first_page_does_not_convert_whole_document():
    svc = PreviewService()
    task = svc.get_or_create_task(1)  # 默认长文档
    assert task.total_pages > 1

    first = dpv_page_first(1, 1, svc)
    task = svc.task_for_doc(1)

    assert first["available"] is True
    assert first["page_no"] == 1
    # 只转换了首页：任务进入 PARTIAL_READY 而非整本 READY
    assert task.state == TaskState.PARTIAL_READY
    assert task.converted_pages == 1
    assert task.converted_pages < task.total_pages


def test_later_pages_loaded_on_demand_and_eventually_ready():
    svc = PreviewService()
    dpv_page_first("paged", 1, svc)
    task = svc.task_for_doc("paged")
    total = task.total_pages

    third = svc.load_page("paged", page_no=3)
    assert third["available"] is True
    assert svc.task_for_doc("paged").converted_pages == 3

    last = svc.load_page("paged", page_no=total)
    assert svc.task_for_doc("paged").state == TaskState.READY
    assert last["next_page_hint"] is None


# ----- 修复点 5：回调按文档标识 -------------------------------------------


def test_callback_must_match_doc_and_task_id():
    svc = PreviewService()
    current = svc.get_or_create_task("new-doc")

    # 旧文档的迟到回调：doc_id 在注册表中不存在
    with pytest.raises(StaleCallback):
        dpv_callback_docid("old-doc", "task-old-a1", {"status": "complete"}, svc)

    # doc 存在但 task_id 是上一份任务的
    with pytest.raises(StaleCallback):
        dpv_callback_docid("new-doc", "task-stale-a1", {"status": "complete"}, svc)

    # attempt 过期也拒绝
    with pytest.raises(StaleCallback):
        dpv_callback_docid(
            "new-doc", current.task_id, {"status": "complete"}, svc, attempt=99
        )

    assert svc.metrics()["stale_callbacks"] == 3
    # 新文档预览未被覆盖
    assert svc.task_for_doc("new-doc").state == TaskState.PENDING


def test_matching_callback_advances_state_and_switching_doc_is_isolated():
    svc = PreviewService()
    svc.get_or_create_task("alpha")
    svc.get_or_create_task("beta")
    alpha = svc.task_for_doc("alpha")
    beta = svc.task_for_doc("beta")

    # alpha 的迟到完成回调不能写到 beta 上
    with pytest.raises(StaleCallback):
        svc.apply_callback("beta", alpha.task_id, {"status": "complete"})
    assert beta.state == TaskState.PENDING

    # beta 自己的回调正常推进到 READY
    result = svc.apply_callback(
        "beta", beta.task_id, {"status": "complete", "pages": beta.total_pages}
    )
    assert result["accepted"] is True
    assert svc.task_for_doc("beta").state == TaskState.READY


def test_failure_callback_marks_task_retryable():
    svc = PreviewService()
    task = svc.get_or_create_task("cb-fail")
    svc.apply_callback(
        "cb-fail",
        task.task_id,
        {"status": "failed", "error_code": "TIMEOUT", "error_message": "转换超时"},
    )
    refreshed = svc.task_for_doc("cb-fail")
    assert refreshed.state == TaskState.FAILED
    assert refreshed.error_code == "TIMEOUT"
    assert svc.retry_view(refreshed)["visible"] is True


# ----- 修复点 6：进度按真实阶段 -------------------------------------------


def test_progress_reflects_real_stages_monotonically():
    svc = PreviewService()
    task = svc.get_or_create_task("prog")

    p0 = dpv_stage_progress("prog", svc)
    assert p0["stage"] == "QUEUED" and p0["percent"] == 5

    svc.load_page("prog", page_no=1)
    p1 = svc.stage_progress(svc.task_for_doc("prog"))
    assert p1["stage"] == "PAGE_SERVING"
    assert p0["percent"] < p1["percent"] < 100

    svc.load_page("prog", page_no=svc.task_for_doc("prog").total_pages)
    p2 = svc.stage_progress(svc.task_for_doc("prog"))
    assert p2["stage"] == "READY" and p2["percent"] == 100

    # 单调不减
    assert p0["percent"] <= p1["percent"] <= p2["percent"]


def test_failed_progress_keeps_real_ratio_and_flags_failure():
    svc = PreviewService()
    svc.load_page("prog-fail", page_no=3, fail_after=2)
    progress = dpv_stage_progress("prog-fail", svc)
    task = svc.task_for_doc("prog-fail")
    assert progress["stage"] == "FAILED"
    assert progress["percent"] < 100
    assert progress["converted_pages"] == task.converted_pages == 2


# ----- 全链路 9 个入口 -----------------------------------------------------


def test_full_pipeline_entrypoints():
    svc = PreviewService()

    loaded = load_docpreview("chain", 1, svc)
    assert loaded["page"]["available"] is True
    assert loaded["document"]["doc_id"] == "chain"

    component = build_docpreview("chain", 1, svc)
    assert component["kind"] == "doc-preview-page"
    assert component["blocks"][0]["token"]

    html = render_docpreview("chain", 1, svc)
    assert 'class="doc-preview"' in html

    report = validate_docpreview("chain", 1, svc)
    assert report["valid"] is True

    assert metrics_docpreview(svc)["pages_served"] >= 1
    assert len(audit_docpreview(svc)) >= 1

    fb = fallback_docpreview("chain-fb", svc)
    assert fb["fallback"] is True and fb["download_url"].endswith("/raw")
    assert fb["retry"]["visible"] is True

    det = determinism_docpreview("chain", 1)
    assert det["deterministic"] is True

    replayed = replay_docpreview(
        (TaskEvent.START, TaskEvent.FIRST_PAGE, TaskEvent.COMPLETE), svc
    )
    assert replayed["final_state"] == "READY"


def test_replay_accepts_single_int_contract_path():
    result = replay_docpreview(int(TaskEvent.START))
    assert result["final_state"] == "CONVERTING"
    assert result["replayed"] == ["START"]
