import pytest
import fullstack.docpreview as mod

CASES = [
    ("dpv_task_fsm", (1,)),
    ("dpv_task_reuse", (1,)),
    ("dpv_retry_visible", (1,)),
    ("dpv_page_first", (1,)),
    ("dpv_callback_docid", (1,)),
    ("dpv_stage_progress", (1,)),
    ("load_docpreview", (1,)),
    ("build_docpreview", (1,)),
    ("render_docpreview", (1,)),
    ("validate_docpreview", (1,)),
    ("metrics_docpreview", (1,)),
    ("audit_docpreview", (1,)),
    ("fallback_docpreview", (1,)),
    ("determinism_docpreview", (1,)),
    ("replay_docpreview", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
