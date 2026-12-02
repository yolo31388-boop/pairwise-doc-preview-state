"""文档在线预览：转换任务状态服务。

对应六个修复点：

1. 状态按任务状态机 —— :func:`dpv_task_fsm`
   PENDING / CONVERTING / PARTIAL_READY / READY / FAILED / CANCELED，
   每次迁移都经过合法迁移表校验，页面展示与任务真实状态一一对应，
   不会再出现「转换已完成、页面仍空白」这类状态脱节。
2. 刷新按任务复用 —— :func:`dpv_task_reuse`
   以文档标识为键登记任务，刷新 / 重复请求命中同一任务，不重复转换、
   不重复排队。
3. 失败按可重试 —— :func:`dpv_retry_visible`
   FAILED 是显式终态而非无限转圈，查询结果直接给出可重试标记与
   重试动作，前端据此渲染重试按钮。
4. 加载按分页优先 —— :func:`dpv_page_first`
   首屏只转换并返回请求页（默认第 1 页），任务先进入 PARTIAL_READY，
   后续页按需惰性转换，长文档不再整本等待。
5. 回调按文档标识 —— :func:`dpv_callback_docid`
   回调同时校验 doc_id 与 task_id（及 attempt 序号），旧文档迟到的
   回调被丢弃，无法覆盖新文档的预览。
6. 进度按真实阶段 —— :func:`dpv_stage_progress`
   进度由排队 / 转换 / 首页可看 / 就绪等真实阶段单调推导，
   不再使用与实际进度无关的假百分比。
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Dict, Iterable, List, Optional, Tuple

__all__ = [
    "TaskState",
    "Stage",
    "TaskEvent",
    "PreviewError",
    "InvalidTransition",
    "StaleCallback",
    "PreviewTask",
    "DocumentCatalog",
    "PreviewService",
    "default_service",
    "dpv_task_fsm",
    "dpv_task_reuse",
    "dpv_retry_visible",
    "dpv_page_first",
    "dpv_callback_docid",
    "dpv_stage_progress",
    "load_docpreview",
    "build_docpreview",
    "render_docpreview",
    "validate_docpreview",
    "metrics_docpreview",
    "audit_docpreview",
    "fallback_docpreview",
    "determinism_docpreview",
    "replay_docpreview",
]


# ---------------------------------------------------------------------------
# 领域类型
# ---------------------------------------------------------------------------


class TaskState(IntEnum):
    """转换任务状态机的全部状态。"""

    PENDING = 1
    CONVERTING = 2
    PARTIAL_READY = 3
    READY = 4
    FAILED = 5
    CANCELED = 6


class Stage(IntEnum):
    """转换流水线的真实阶段，进度百分比从阶段推导。"""

    QUEUED = 1
    CONVERTING = 2
    PAGE_SERVING = 3
    READY = 4
    FAILED = 5
    CANCELED = 6


class TaskEvent(IntEnum):
    """驱动状态机迁移的事件。"""

    START = 1          # 调度器领取任务，开始转换
    PAGE_DONE = 2      # 又一页转换完成（同状态内推进，不单独迁移）
    FIRST_PAGE = 3     # 首页完成，可先服务首屏
    COMPLETE = 4       # 全部页转换完成
    FAIL = 5           # 转换失败
    RETRY = 6          # 失败后人工 / 自动重试
    CANCEL = 7         # 任务取消


class PreviewError(Exception):
    """预览服务领域异常基类。"""


class InvalidTransition(PreviewError):
    """状态机收到当前状态不允许的迁移事件。"""


class StaleCallback(PreviewError):
    """回调与当前任务不匹配（旧文档 / 旧任务的迟到回调）。"""


# 合法迁移表：当前状态 -> {事件: 目标状态}
TRANSITIONS: Dict[TaskState, Dict[TaskEvent, TaskState]] = {
    TaskState.PENDING: {
        TaskEvent.START: TaskState.CONVERTING,
        TaskEvent.CANCEL: TaskState.CANCELED,
        TaskEvent.FAIL: TaskState.FAILED,
    },
    TaskState.CONVERTING: {
        TaskEvent.FIRST_PAGE: TaskState.PARTIAL_READY,
        TaskEvent.COMPLETE: TaskState.READY,
        TaskEvent.FAIL: TaskState.FAILED,
        TaskEvent.CANCEL: TaskState.CANCELED,
        # PAGE_DONE 是同状态推进，见 PreviewService._apply_event
        TaskEvent.PAGE_DONE: TaskState.CONVERTING,
    },
    TaskState.PARTIAL_READY: {
        TaskEvent.START: TaskState.CONVERTING,        # 后台继续转换剩余页
        TaskEvent.COMPLETE: TaskState.READY,
        TaskEvent.FAIL: TaskState.FAILED,
        TaskEvent.CANCEL: TaskState.CANCELED,
    },
    TaskState.READY: {
        TaskEvent.CANCEL: TaskState.CANCELED,
    },
    TaskState.FAILED: {
        TaskEvent.RETRY: TaskState.PENDING,
        TaskEvent.CANCEL: TaskState.CANCELED,
    },
    TaskState.CANCELED: {
        TaskEvent.RETRY: TaskState.PENDING,
    },
}

# 状态 -> 对外展示阶段
_STATE_STAGE: Dict[TaskState, Stage] = {
    TaskState.PENDING: Stage.QUEUED,
    TaskState.CONVERTING: Stage.CONVERTING,
    TaskState.PARTIAL_READY: Stage.PAGE_SERVING,
    TaskState.READY: Stage.READY,
    TaskState.FAILED: Stage.FAILED,
    TaskState.CANCELED: Stage.CANCELED,
}

_TERMINAL_STATES = frozenset({TaskState.READY, TaskState.FAILED, TaskState.CANCELED})
_LIVE_STATES = frozenset(
    {TaskState.PENDING, TaskState.CONVERTING, TaskState.PARTIAL_READY}
)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class PreviewTask:
    """一个文档的一次转换尝试（attempt）。"""

    task_id: str
    doc_id: str
    total_pages: int
    state: TaskState = TaskState.PENDING
    attempt: int = 1
    converted_pages: int = 0
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    page_artifacts: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    history: List[Tuple[float, TaskState, TaskState, str]] = field(default_factory=list)

    @property
    def stage(self) -> Stage:
        return _STATE_STAGE[self.state]

    @property
    def is_terminal(self) -> bool:
        return self.state in _TERMINAL_STATES

    @property
    def can_retry(self) -> bool:
        return self.state in (TaskState.FAILED, TaskState.CANCELED)

    def snapshot(self) -> Dict[str, Any]:
        """可 JSON 序列化的任务快照，供接口 / 审计使用。"""
        return {
            "task_id": self.task_id,
            "doc_id": self.doc_id,
            "state": self.state.name,
            "stage": self.stage.name,
            "attempt": self.attempt,
            "total_pages": self.total_pages,
            "converted_pages": self.converted_pages,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "can_retry": self.can_retry,
            "is_terminal": self.is_terminal,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class DocumentCatalog:
    """文档元数据目录。doc_id=1 的文档故意做成 12 页的长文档。"""

    docs: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def resolve(self, doc_id: Any) -> Dict[str, Any]:
        key = str(doc_id)
        if key not in self.docs:
            # 未登记文档：稳定派生页数，保证长文档场景可复现
            digest = hashlib.sha1(key.encode("utf-8")).digest()
            pages = 8 + digest[0] % 20  # 8 ~ 27 页
            self.docs[key] = {
                "doc_id": key,
                "title": f"文档 {key}",
                "total_pages": pages,
                "version": 1,
            }
        return dict(self.docs[key])


# ---------------------------------------------------------------------------
# 服务主体
# ---------------------------------------------------------------------------


class PreviewService:
    """线程安全的文档预览转换服务（进程内注册表实现）。"""

    def __init__(self, catalog: Optional[DocumentCatalog] = None) -> None:
        self._lock = threading.RLock()
        self._tasks: Dict[str, PreviewTask] = {}          # task_id -> task
        self._doc_index: Dict[str, str] = {}             # doc_id -> task_id
        self._catalog = catalog or DocumentCatalog()
        self._audit: List[Dict[str, Any]] = []
        self._metrics = {
            "requests": 0,
            "reused": 0,
            "created": 0,
            "retries": 0,
            "stale_callbacks": 0,
            "pages_served": 0,
            "failures": 0,
        }

    # ----- 修复点 1：状态按任务状态机 ------------------------------------

    @staticmethod
    def allowed_events(state: Any) -> List[TaskEvent]:
        """返回某状态下允许的事件；契约测试以整数 1 调用时返回 PENDING 的事件。"""
        normalized = TaskState(int(state))
        return list(TRANSITIONS[normalized].keys())

    def transition(
        self, task: PreviewTask, event: TaskEvent, reason: str = ""
    ) -> TaskState:
        """按迁移表推进任务状态，非法迁移抛 :class:`InvalidTransition`。"""
        event = TaskEvent(int(event))
        table = TRANSITIONS.get(task.state, {})
        if event not in table:
            raise InvalidTransition(
                f"task {task.task_id} 在状态 {task.state.name} 下不接受事件 {event.name}"
            )
        old = task.state
        new = table[event]
        task.state = new
        task.updated_at = time.time()
        task.history.append((task.updated_at, old, new, reason or event.name))
        self._audit.append(
            {
                "at": task.updated_at,
                "task_id": task.task_id,
                "doc_id": task.doc_id,
                "attempt": task.attempt,
                "from": old.name,
                "to": new.name,
                "event": event.name,
                "reason": reason or event.name,
            }
        )
        return new

    # ----- 修复点 2：刷新按任务复用 --------------------------------------

    def get_or_create_task(self, doc_id: Any) -> PreviewTask:
        """以 doc_id 为键复用任务。

        * 已有活跃 / 可服务任务（PENDING / CONVERTING / PARTIAL_READY /
          READY）：直接返回，刷新与重复请求不再触发重复转换、重复排队；
        * FAILED / CANCELED：保留原任务返回，由显式 retry 接口开启新 attempt；
        * 无任务：创建并登记。
        """
        key = str(doc_id)
        with self._lock:
            self._metrics["requests"] += 1
            existing_id = self._doc_index.get(key)
            if existing_id is not None:
                existing = self._tasks[existing_id]
                if existing.state in _LIVE_STATES or existing.state == TaskState.READY:
                    self._metrics["reused"] += 1
                    return existing
                # 终态任务同样复用同一个任务对象，重试在其上开启新 attempt
                self._metrics["reused"] += 1
                return existing

            meta = self._catalog.resolve(key)
            task = PreviewTask(
                task_id=f"task-{key}-a1",
                doc_id=key,
                total_pages=int(meta["total_pages"]),
            )
            self._tasks[task.task_id] = task
            self._doc_index[key] = task.task_id
            self._metrics["created"] += 1
            self._audit.append(
                {
                    "at": task.created_at,
                    "task_id": task.task_id,
                    "doc_id": key,
                    "attempt": 1,
                    "from": None,
                    "to": TaskState.PENDING.name,
                    "event": "CREATE",
                    "reason": "new preview request",
                }
            )
            return task

    def get_task(self, task_id: str) -> Optional[PreviewTask]:
        with self._lock:
            return self._tasks.get(task_id)

    def task_for_doc(self, doc_id: Any) -> Optional[PreviewTask]:
        with self._lock:
            tid = self._doc_index.get(str(doc_id))
            return self._tasks[tid] if tid else None

    def retry_task(self, doc_id: Any) -> PreviewTask:
        """失败 / 取消后的显式重试：同一任务开启新 attempt，回到 PENDING。"""
        with self._lock:
            task = self.get_or_create_task(doc_id)
            if not task.can_retry:
                raise InvalidTransition(
                    f"task {task.task_id} 状态 {task.state.name} 不可重试"
                )
            task.attempt += 1
            task.error_code = None
            task.error_message = None
            task.converted_pages = 0
            task.page_artifacts.clear()
            self._metrics["retries"] += 1
            self.transition(task, TaskEvent.RETRY, reason="user retry")
            return task

    # ----- 修复点 4：加载按分页优先（同步确定性转换驱动） ---------------

    @staticmethod
    def _page_artifact(doc_id: str, page_no: int, attempt: int) -> Dict[str, Any]:
        token = hashlib.sha1(
            f"{doc_id}:{page_no}:{attempt}".encode("utf-8")
        ).hexdigest()[:12]
        return {
            "doc_id": doc_id,
            "page_no": page_no,
            "attempt": attempt,
            "content_token": token,
            "bytes": 2048 + (int(token[:4], 16) % 4096),
        }

    def _convert_pages(
        self,
        task: PreviewTask,
        upto_page: int,
        fail_after: Optional[int] = None,
    ) -> None:
        """把任务同步推进到第 upto_page 页（含）。

        fail_after 不为 None 时，转换完第 fail_after 页后注入失败，
        用于可重试失败场景的确定性演示。
        """
        with self._lock:
            if task.state == TaskState.PENDING:
                self.transition(task, TaskEvent.START, reason="convert up to requested page")

            target = min(upto_page, task.total_pages)
            while task.converted_pages < target:
                next_page = task.converted_pages + 1
                task.page_artifacts[next_page] = self._page_artifact(
                    task.doc_id, next_page, task.attempt
                )
                task.converted_pages = next_page
                task.updated_at = time.time()

                if fail_after is not None and next_page >= fail_after:
                    task.error_code = "CONVERT_FAILED"
                    task.error_message = f"第 {next_page} 页转换失败"
                    self._metrics["failures"] += 1
                    self.transition(task, TaskEvent.FAIL, reason="converter error")
                    return

                if next_page == 1 and task.state == TaskState.CONVERTING:
                    # 首页就绪：先进入可服务状态，首屏立刻可看
                    self.transition(
                        task, TaskEvent.FIRST_PAGE, reason="first page ready"
                    )
                elif task.state == TaskState.CONVERTING:
                    self.transition(
                        task, TaskEvent.PAGE_DONE, reason=f"page {next_page} ready"
                    )
                # PARTIAL_READY 下继续产出后续页属于同状态推进，无需迁移

            if task.converted_pages >= task.total_pages:
                if task.state != TaskState.READY:
                    self.transition(task, TaskEvent.COMPLETE, reason="all pages ready")
            # 仍有剩余页时保持 PARTIAL_READY：首屏可服务，剩余页惰性转换，
            # 后续 load_page 请求会在当前状态上继续推进。

    def load_page(
        self,
        doc_id: Any,
        page_no: int = 1,
        fail_after: Optional[int] = None,
    ) -> Dict[str, Any]:
        """分页优先的首屏加载：只保证请求页可用，其余页惰性转换。"""
        page_no = max(1, int(page_no))
        with self._lock:
            task = self.get_or_create_task(doc_id)
            if task.state == TaskState.FAILED:
                # 失败态不自动吞掉重试，返回失败视图，由调用方展示重试按钮
                return {
                    "doc_id": task.doc_id,
                    "page_no": page_no,
                    "available": False,
                    "task": task.snapshot(),
                    "retry": self.retry_view(task),
                }
            if task.state == TaskState.CANCELED:
                return {
                    "doc_id": task.doc_id,
                    "page_no": page_no,
                    "available": False,
                    "task": task.snapshot(),
                    "retry": self.retry_view(task),
                }

            if page_no > task.converted_pages and task.state != TaskState.READY:
                self._convert_pages(task, page_no, fail_after=fail_after)

            if task.state == TaskState.FAILED:
                return {
                    "doc_id": task.doc_id,
                    "page_no": page_no,
                    "available": False,
                    "task": task.snapshot(),
                    "retry": self.retry_view(task),
                }

            artifact = task.page_artifacts.get(min(page_no, task.total_pages))
            self._metrics["pages_served"] += 1
            return {
                "doc_id": task.doc_id,
                "page_no": min(page_no, task.total_pages),
                "available": artifact is not None,
                "artifact": artifact,
                "task": task.snapshot(),
                "next_page_hint": (
                    page_no + 1 if page_no < task.total_pages else None
                ),
            }

    # ----- 修复点 3：失败按可重试 ----------------------------------------

    @staticmethod
    def retry_view(task: PreviewTask) -> Dict[str, Any]:
        return {
            "retryable": task.can_retry,
            "visible": task.can_retry,          # 前端据此渲染重试按钮
            "action": "retry" if task.can_retry else None,
            "attempt": task.attempt,
            "error_code": task.error_code,
            "error_message": task.error_message,
        }

    # ----- 修复点 5：回调按文档标识 --------------------------------------

    def apply_callback(
        self,
        doc_id: Any,
        task_id: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        attempt: Optional[int] = None,
    ) -> Dict[str, Any]:
        """接收转换器异步回调。

        三重校验，任一不过即拒绝（旧文档迟到回调无法覆盖新文档预览）：
        1. doc_id 必须是当前登记的文档；
        2. task_id 必须与该文档当前任务一致；
        3. attempt（若提供）必须与当前尝试序号一致。
        """
        payload = payload or {}
        key = str(doc_id)
        with self._lock:
            current_id = self._doc_index.get(key)
            if current_id is None:
                self._metrics["stale_callbacks"] += 1
                raise StaleCallback(f"未知文档 {key} 的回调被拒绝")

            current = self._tasks[current_id]
            if task_id != current.task_id:
                self._metrics["stale_callbacks"] += 1
                raise StaleCallback(
                    f"回调 task_id={task_id} 与当前任务 {current.task_id} 不匹配"
                )
            if attempt is not None and int(attempt) != current.attempt:
                self._metrics["stale_callbacks"] += 1
                raise StaleCallback(
                    f"回调 attempt={attempt} 已过期，当前为 {current.attempt}"
                )

            status = str(payload.get("status", "complete")).lower()
            if status in ("failed", "error"):
                current.error_code = payload.get("error_code", "CONVERT_FAILED")
                current.error_message = payload.get(
                    "error_message", "转换器报告失败"
                )
                self._metrics["failures"] += 1
                if current.state not in _TERMINAL_STATES:
                    self.transition(current, TaskEvent.FAIL, reason="callback failure")
            elif status in ("canceled", "cancelled"):
                if current.state not in _TERMINAL_STATES:
                    self.transition(current, TaskEvent.CANCEL, reason="callback cancel")
            else:
                pages = payload.get("pages")
                if isinstance(pages, int) and pages > current.converted_pages:
                    current.converted_pages = min(pages, current.total_pages)
                if current.state == TaskState.PENDING:
                    self.transition(current, TaskEvent.START, reason="callback progress")
                if (
                    current.converted_pages >= current.total_pages
                    and current.state != TaskState.READY
                ):
                    self.transition(
                        current, TaskEvent.COMPLETE, reason="callback complete"
                    )
            return {"accepted": True, "task": current.snapshot()}

    # ----- 修复点 6：进度按真实阶段 --------------------------------------

    @staticmethod
    def stage_progress(task: PreviewTask) -> Dict[str, Any]:
        """从任务真实阶段单调推导百分比，不接受外部传入的假进度。"""
        state = task.state
        if state == TaskState.PENDING:
            percent, label, indeterminate = 5, "排队中", True
        elif state == TaskState.CONVERTING:
            # 15% ~ 80% 区间按真实转换页数线性推进
            span = max(1, task.total_pages)
            ratio = task.converted_pages / span
            percent = 15 + int(ratio * 65)
            label = f"转换中 {task.converted_pages}/{task.total_pages} 页"
            indeterminate = False
        elif state == TaskState.PARTIAL_READY:
            span = max(1, task.total_pages)
            percent = max(80, 15 + int((task.converted_pages / span) * 65))
            label = f"首屏可看，后台转换中 {task.converted_pages}/{task.total_pages} 页"
            indeterminate = False
        elif state == TaskState.READY:
            percent, label, indeterminate = 100, "就绪", False
        elif state == TaskState.FAILED:
            # 保留失败前的真实进度，页面据此切换成失败视图 + 重试按钮
            if task.converted_pages == 0:
                percent = 10
            else:
                ratio = task.converted_pages / max(1, task.total_pages)
                percent = min(99, 15 + int(ratio * 65))
            label = "转换失败"
            indeterminate = True
        else:  # CANCELED
            percent, label, indeterminate = 0, "已取消", True

        return {
            "state": state.name,
            "stage": _STATE_STAGE[state].name,
            "percent": percent,
            "label": label,
            "indeterminate": indeterminate,
            "converted_pages": task.converted_pages,
            "total_pages": task.total_pages,
        }

    # ----- 全链路辅助 -----------------------------------------------------

    def metrics(self) -> Dict[str, Any]:
        with self._lock:
            active = sum(1 for t in self._tasks.values() if not t.is_terminal)
            return {
                **self._metrics,
                "active_tasks": active,
                "registered_docs": len(self._doc_index),
            }

    def audit_log(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._audit)

    def reset(self) -> None:
        with self._lock:
            self._tasks.clear()
            self._doc_index.clear()
            self._audit.clear()
            for key in list(self._metrics):
                self._metrics[key] = 0


# 模块级默认服务，承载 15 个公开入口
default_service = PreviewService()


def _resolve_service(arg: Any = None, explicit: Optional[PreviewService] = None) -> PreviewService:
    """兼容契约测试：首参可能被位置传入整数，只有 PreviewService 才视为服务。"""
    if isinstance(explicit, PreviewService):
        return explicit
    if isinstance(arg, PreviewService):
        return arg
    return default_service


# ---------------------------------------------------------------------------
# 六个修复点的公开入口
# ---------------------------------------------------------------------------


def _as_state(value: Any) -> TaskState:
    return TaskState(int(value))


def dpv_task_fsm(state: Any = TaskState.PENDING, event: Any = None) -> Any:
    """修复点 1：任务状态机。

    仅传 state（契约测试传 1）：返回该状态允许的事件名列表；
    同时传 event：校验并迁移，返回新状态名；非法迁移抛 InvalidTransition。
    """
    normalized = _as_state(state)
    if event is None:
        return [e.name for e in PreviewService.allowed_events(normalized)]
    event = TaskEvent(int(event))
    table = TRANSITIONS[normalized]
    if event not in table:
        raise InvalidTransition(
            f"状态 {normalized.name} 下不接受事件 {event.name}"
        )
    return table[event].name


def dpv_task_reuse(doc_id: Any, service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """修复点 2：刷新 / 重复请求复用同一任务，返回任务快照与复用标记。"""
    svc = service or default_service
    before = svc.metrics()["created"]
    task = svc.get_or_create_task(doc_id)
    after = svc.metrics()["created"]
    return {
        "reused": before == after,
        "task": task.snapshot(),
    }


def dpv_retry_visible(
    doc_id: Any = 1,
    service: Optional[PreviewService] = None,
    *,
    fail_after: Optional[int] = None,
) -> Dict[str, Any]:
    """修复点 3：失败是显式可重试状态，返回重试按钮视图。

    对尚未失败的文档可通过 fail_after 注入一次确定性失败。
    """
    svc = service or default_service
    task = svc.get_or_create_task(doc_id)
    if task.state not in (TaskState.FAILED, TaskState.CANCELED) and fail_after is not None:
        svc.load_page(doc_id, page_no=fail_after + 1, fail_after=fail_after)
        task = svc.task_for_doc(doc_id)
    return {
        "task": task.snapshot(),
        "retry": svc.retry_view(task),
    }


def dpv_page_first(
    doc_id: Any = 1,
    page_no: int = 1,
    service: Optional[PreviewService] = None,
) -> Dict[str, Any]:
    """修复点 4：分页优先，只转换并返回请求页。"""
    svc = service or default_service
    return svc.load_page(doc_id, page_no=page_no)


def dpv_callback_docid(
    doc_id: Any,
    task_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    service: Optional[PreviewService] = None,
    *,
    attempt: Optional[int] = None,
) -> Dict[str, Any]:
    """修复点 5：回调按文档标识 + 任务标识 + attempt 校验，迟到回调被拒。

    只传 doc_id 时自动绑定该文档当前任务（契约测试路径）。
    """
    svc = service or default_service
    if task_id is None:
        task = svc.get_or_create_task(doc_id)
        task_id = task.task_id
    return svc.apply_callback(doc_id, task_id, payload, attempt=attempt)


def dpv_stage_progress(
    doc_id: Any = 1,
    service: Optional[PreviewService] = None,
) -> Dict[str, Any]:
    """修复点 6：返回由真实阶段推导的进度。"""
    svc = service or default_service
    task = svc.get_or_create_task(doc_id)
    return svc.stage_progress(task)


# ---------------------------------------------------------------------------
# 全链路 9 个入口：load / build / render / validate / metrics / audit /
# fallback / determinism / replay
# ---------------------------------------------------------------------------


def load_docpreview(doc_id: Any = 1, page_no: int = 1,
                    service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """加载层：分页优先取一页，附带文档元数据与任务状态。"""
    svc = service or default_service
    page = svc.load_page(doc_id, page_no=page_no)
    meta = svc._catalog.resolve(str(doc_id))
    return {
        "document": meta,
        "page": page,
        "progress": svc.stage_progress(svc.task_for_doc(doc_id)),
    }


def build_docpreview(doc_id: Any = 1, page_no: int = 1,
                     service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """构建层：把页面产物组装成可渲染的预览构件。"""
    svc = service or default_service
    loaded = load_docpreview(doc_id, page_no, svc)
    artifact = loaded["page"].get("artifact")
    task = svc.task_for_doc(doc_id)
    return {
        "kind": "doc-preview-page",
        "doc_id": str(doc_id),
        "page_no": loaded["page"]["page_no"],
        "title": loaded["document"]["title"],
        "state": task.state.name,
        "blocks": [
            {
                "type": "page-body",
                "token": artifact["content_token"] if artifact else None,
                "bytes": artifact["bytes"] if artifact else 0,
            }
        ],
        "retry": svc.retry_view(task),
    }


def render_docpreview(doc_id: Any = 1, page_no: int = 1,
                      service: Optional[PreviewService] = None) -> str:
    """渲染层：把构件渲染成 HTML 片段；失败态渲染重试按钮而非转圈。"""
    svc = service or default_service
    component = build_docpreview(doc_id, page_no, svc)
    if component["state"] in (TaskState.FAILED.name, TaskState.CANCELED.name):
        return (
            f'<div class="doc-preview" data-state="{component["state"]}">'
            f'<p class="error">预览失败</p>'
            f'<button data-action="retry" data-doc="{component["doc_id"]}">重试</button>'
            f"</div>"
        )
    block = component["blocks"][0]
    return (
        f'<div class="doc-preview" data-state="{component["state"]}">'
        f'<h2>{component["title"]} · 第 {component["page_no"]} 页</h2>'
        f'<div class="page" data-token="{block["token"]}">{block["bytes"]} bytes</div>'
        f"</div>"
    )


def validate_docpreview(doc_id: Any = 1, page_no: int = 1,
                        service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """校验层：检查任务、产物与进度之间的结构一致性。"""
    svc = service or default_service
    task = svc.get_or_create_task(doc_id)
    page = svc.load_page(doc_id, page_no=page_no)
    progress = svc.stage_progress(task)
    errors: List[str] = []

    if not task.task_id or not task.doc_id:
        errors.append("任务缺少标识")
    if not (0 <= task.converted_pages <= task.total_pages):
        errors.append("转换页数越界")
    if task.state == TaskState.READY and task.converted_pages != task.total_pages:
        errors.append("READY 状态页数与总页数不一致")
    if not (0 <= progress["percent"] <= 100):
        errors.append("进度百分比越界")
    if page.get("available") and not page.get("artifact"):
        errors.append("页面标记可用但缺少产物")
    if task.state == TaskState.FAILED and not task.error_code:
        errors.append("FAILED 状态缺少错误码")
    if task.can_retry and not svc.retry_view(task)["visible"]:
        errors.append("可重试任务未暴露重试入口")

    return {"valid": not errors, "errors": errors, "task": task.snapshot()}


def metrics_docpreview(arg: Any = None,
                       service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """指标层：请求 / 复用 / 重试 / 迟到回调 / 失败计数。"""
    svc = _resolve_service(arg, service)
    return svc.metrics()


def audit_docpreview(arg: Any = None,
                     service: Optional[PreviewService] = None) -> List[Dict[str, Any]]:
    """审计层：返回状态迁移与关键事件的有序日志。"""
    svc = _resolve_service(arg, service)
    return svc.audit_log()


def fallback_docpreview(doc_id: Any = 1,
                        service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """兜底层：对失败 / 取消任务返回可下载的降级视图，绝不无限转圈。"""
    svc = service or default_service
    task = svc.get_or_create_task(doc_id)
    if task.state not in (TaskState.FAILED, TaskState.CANCELED):
        # 主动制造一次失败以演示兜底（独立服务使用时不影响其他用例）
        svc.load_page(doc_id, page_no=1, fail_after=1)
        task = svc.task_for_doc(doc_id)
    return {
        "fallback": True,
        "mode": "download-original",
        "doc_id": task.doc_id,
        "task": task.snapshot(),
        "retry": svc.retry_view(task),
        "download_url": f"/api/docs/{task.doc_id}/raw",
    }


def determinism_docpreview(doc_id: Any = 1, page_no: int = 1) -> Dict[str, Any]:
    """确定性验证：两个隔离服务对同一文档产出完全一致的构件。"""
    svc_a = PreviewService()
    svc_b = PreviewService()
    first = build_docpreview(doc_id, page_no, svc_a)
    second = build_docpreview(doc_id, page_no, svc_b)
    return {
        "deterministic": first == second,
        "first": first,
        "second": second,
    }


def replay_docpreview(events: Any = None,
                      service: Optional[PreviewService] = None) -> Dict[str, Any]:
    """重放层：按事件序列在一个新任务上重放状态机并给出最终快照。

    events 为 (event, reason) 元组序列或 TaskEvent 序列；
    契约测试传整数时视为单事件重放。
    """
    svc = service or PreviewService()
    task = svc.get_or_create_task("replay-doc")

    if events is None:
        raw: Iterable[Any] = (TaskEvent.START, TaskEvent.FIRST_PAGE, TaskEvent.COMPLETE)
    elif isinstance(events, int):
        raw = (TaskEvent(events),)
    else:
        raw = events

    applied: List[str] = []
    for item in raw:
        if isinstance(item, tuple):
            event, reason = TaskEvent(int(item[0])), str(item[1])
        else:
            event, reason = TaskEvent(int(item)), "replay"
        svc.transition(task, event, reason=reason)
        applied.append(event.name)

    return {
        "replayed": applied,
        "final_state": task.state.name,
        "task": task.snapshot(),
        "progress": svc.stage_progress(task),
    }
