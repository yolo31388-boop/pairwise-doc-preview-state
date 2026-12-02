# pairwise-doc-preview-state

## 领域

应用开发

## 主题

文档预览转换状态

## 说明

状态按任务状态机、刷新按任务复用、回调按文档标识。

## 目录

- `fullstack/__init__.py`
- `fullstack/docpreview.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_docpreview.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
