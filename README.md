# pairwise-doc-preview-state

## 领域

应用开发

## 主题

文档预览转换状态

## 说明

状态按任务状态机、刷新按任务复用、回调按文档标识。

六个修复点与入口的对应关系：

| 缺陷 | 修复 | 入口 |
| --- | --- | --- |
| 转换完成页面仍空白，状态与页面脱节 | 显式任务状态机，迁移经合法迁移表校验，非法迁移抛 `InvalidTransition` | `dpv_task_fsm` |
| 刷新触发重复转换、重复排队 | 以 `doc_id` 登记任务，活跃/终态任务一律复用，重试只开新 attempt | `dpv_task_reuse` |
| 失败只转圈、无重试入口 | FAILED/CANCELED 为显式终态，返回 `retry.visible` 重试视图 | `dpv_retry_visible` |
| 长文档整本加载，首屏十几秒 | 分页优先，只转换请求页，先进入 `PARTIAL_READY`，后续页惰性加载 | `dpv_page_first` |
| 旧文档迟到回调覆盖新文档 | 回调三重校验 `doc_id` + `task_id` + `attempt`，不匹配抛 `StaleCallback` | `dpv_callback_docid` |
| 进度与真实阶段无关 | 百分比由排队/转换/首屏可看/就绪等真实阶段单调推导 | `dpv_stage_progress` |

状态机：

```
PENDING ──START──▶ CONVERTING ──FIRST_PAGE──▶ PARTIAL_READY ──COMPLETE──▶ READY
   │                  │  └────────COMPLETE──────────────┘                  │
   │                  └──FAIL──▶ FAILED ◀──────────── FAIL ────────────────┤
   └──CANCEL──▶ CANCELED ◀────────CANCEL───────────────────────────────────┘
FAILED/CANCELED ──RETRY──▶ PENDING（同一任务，attempt +1）
```

## 目录

- `fullstack/__init__.py`
- `fullstack/docpreview.py`：预览转换服务（`PreviewService` + 15 个公开入口）
- `tests/test_docpreview.py`：15 个参数化契约用例
- `tests/test_fixes.py`：六个修复点的端到端场景用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。实现后：31 个用例全部通过。
