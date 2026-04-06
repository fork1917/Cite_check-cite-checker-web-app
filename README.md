# Cite Check

一个用于检测参考文献是否“疑似 AI 幻觉引用”的轻量应用。

支持：
- 上传 `.bib` 文件
- 直接粘贴 BibTeX 内容
- 自动清洗输入（移除 `@String`、分隔符、注释、格式归一）
- 自动检测引用是否存在（DOI / arXiv / Crossref 标题匹配）

## 运行

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

打开浏览器访问：`http://127.0.0.1:5000`

## 状态说明

- `exists`: 已找到较可靠的外部证据
- `uncertain`: 找到部分匹配，建议人工复核
- `suspicious`: 未找到可靠匹配，疑似幻觉引用

## 备注

当前实现是“工程可用的启发式检测”，不是绝对真值判定。
建议将 `suspicious` 与 `uncertain` 条目做人工二次核查。
