import re
import threading
import uuid
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

USER_AGENT = "cite-checker/0.1 (mailto:example@example.com)"
REQUEST_TIMEOUT = 12
MAX_WORKERS = max(4, min(32, (os.cpu_count() or 4) * 4))
jobs: Dict[str, Dict] = {}
jobs_lock = threading.Lock()
history_lock = threading.Lock()
HISTORY_PATH = Path(__file__).with_name("history.json")
history_items: List[Dict] = []


def normalize_text(text: str) -> str:
    if not text:
        return ""
    t = text.lower()
    t = re.sub(r"\\[a-zA-Z]+", " ", t)  # latex commands
    t = t.replace("{", " ").replace("}", " ")
    t = t.replace("\\&", "&")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def clean_bib_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    cleaned_lines: List[str] = []
    for line in lines:
        s = line.strip()
        if not s:
            cleaned_lines.append("")
            continue
        if re.match(r"^\s*@string\s*\(", s, flags=re.IGNORECASE):
            continue
        if s.startswith("%"):
            continue
        if re.match(r"^[\*\-=_#]{6,}$", s):
            continue
        cleaned_lines.append(line)
    text = "\n".join(cleaned_lines)
    text = re.sub(r"@\s*inproceedings", "@inproceedings", text, flags=re.IGNORECASE)
    text = re.sub(r"@\s*article", "@article", text, flags=re.IGNORECASE)
    text = re.sub(r"@\s*incollection", "@incollection", text, flags=re.IGNORECASE)
    return text.strip()


def _extract_balanced_block(text: str, start_idx: int) -> Tuple[str, int]:
    opening = text[start_idx]
    closing = "}" if opening == "{" else ")"
    depth = 0
    i = start_idx
    in_quote = False
    while i < len(text):
        ch = text[i]
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_quote = not in_quote
        if not in_quote:
            if ch == opening:
                depth += 1
            elif ch == closing:
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1], i + 1
        i += 1
    return text[start_idx:], len(text)


def extract_entries(cleaned_text: str) -> List[str]:
    entries: List[str] = []
    i = 0
    while i < len(cleaned_text):
        at = cleaned_text.find("@", i)
        if at == -1:
            break
        m = re.match(r"@([A-Za-z]+)\s*([\{\(])", cleaned_text[at:])
        if not m:
            i = at + 1
            continue
        open_idx = at + m.end() - 1
        block, end = _extract_balanced_block(cleaned_text, open_idx)
        entry = cleaned_text[at : open_idx] + block
        entries.append(entry.strip())
        i = end
    return entries


def split_top_level_csv(text: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    brace_depth = 0
    quote = False
    for i, ch in enumerate(text):
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            quote = not quote
        if not quote:
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "," and brace_depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def strip_wrapping(value: str) -> str:
    v = value.strip().rstrip(",").strip()
    if len(v) >= 2 and ((v[0] == "{" and v[-1] == "}") or (v[0] == '"' and v[-1] == '"')):
        return v[1:-1].strip()
    return v


def parse_entry(entry_text: str) -> Optional[Dict[str, str]]:
    header = re.match(r"@\s*([A-Za-z]+)\s*[\{\(]\s*([^,\s]+)\s*,", entry_text)
    if not header:
        return None
    entry_type = header.group(1).lower()
    cite_key = header.group(2).strip()
    body_start = header.end()
    body_end = max(entry_text.rfind("}"), entry_text.rfind(")"))
    if body_end <= body_start:
        return None
    body = entry_text[body_start:body_end].strip()
    fields: Dict[str, str] = {"entry_type": entry_type, "cite_key": cite_key}
    for piece in split_top_level_csv(body):
        if "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        key = k.strip().lower()
        val = strip_wrapping(v)
        fields[key] = val
    return fields


def read_uploaded_file(file_storage) -> str:
    if not file_storage or not file_storage.filename:
        return ""
    raw = file_storage.read()
    for enc in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


def check_doi_exists(doi: str) -> Optional[Dict[str, str]]:
    doi = doi.strip()
    if not doi:
        return None
    url = f"https://api.crossref.org/works/{doi}"
    try:
        resp = requests.get(url, timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT})
        if resp.status_code == 200:
            item = resp.json().get("message", {})
            title = (item.get("title") or [""])[0]
            year = ((item.get("issued") or {}).get("date-parts") or [[None]])[0][0]
            return {
                "source": "Crossref DOI",
                "title": title or "",
                "year": str(year) if year else "",
                "url": item.get("URL", f"https://doi.org/{doi}"),
            }
    except requests.RequestException:
        return None
    return None


def check_arxiv_exists(text_blob: str) -> Optional[Dict[str, str]]:
    m = re.search(r"(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?", text_blob, flags=re.IGNORECASE)
    if not m:
        return None
    arxiv_id = m.group(1)
    try:
        resp = requests.get(
            f"https://export.arxiv.org/api/query?id_list={arxiv_id}",
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code == 200 and "<entry>" in resp.text:
            title_m = re.search(r"<title>\s*(.*?)\s*</title>", resp.text, flags=re.DOTALL)
            title = ""
            if title_m:
                title = re.sub(r"\s+", " ", title_m.group(1)).strip()
            return {
                "source": "arXiv",
                "title": title,
                "year": "",
                "url": f"https://arxiv.org/abs/{arxiv_id}",
            }
    except requests.RequestException:
        return None
    return None


def query_crossref_by_title(title: str, year: str, author: str) -> Optional[Dict[str, str]]:
    if not title:
        return None
    params = {"query.title": title, "rows": 5}
    try:
        resp = requests.get(
            "https://api.crossref.org/works",
            params=params,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code != 200:
            return None
        items = (resp.json().get("message", {}) or {}).get("items", []) or []
    except requests.RequestException:
        return None

    nt = normalize_text(title)
    best = None
    best_score = 0.0
    for it in items:
        c_title = ((it.get("title") or [""]) or [""])[0]
        sim = SequenceMatcher(None, nt, normalize_text(c_title)).ratio()
        c_year = ((it.get("issued") or {}).get("date-parts") or [[None]])[0][0]
        year_bonus = 0.08 if year and str(c_year) == str(year) else 0.0
        score = sim + year_bonus
        if score > best_score:
            best_score = score
            best = {
                "source": "Crossref Title",
                "title": c_title or "",
                "year": str(c_year) if c_year else "",
                "url": it.get("URL", ""),
                "score": score,
            }
    if not best:
        return None
    if author:
        first_author = ((items[0].get("author") or [{}])[0] or {}).get("family", "")
        if first_author and normalize_text(first_author) in normalize_text(author):
            best["score"] += 0.02
    return best


def query_openalex_by_title(title: str, year: str, author: str) -> Optional[Dict[str, str]]:
    if not title:
        return None
    params = {"search": title, "per-page": 5}
    try:
        resp = requests.get(
            "https://api.openalex.org/works",
            params=params,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code != 200:
            return None
        items = (resp.json() or {}).get("results", []) or []
    except requests.RequestException:
        return None

    nt = normalize_text(title)
    best = None
    best_score = 0.0
    for it in items:
        c_title = it.get("display_name", "") or ""
        sim = SequenceMatcher(None, nt, normalize_text(c_title)).ratio()
        c_year = it.get("publication_year")
        year_bonus = 0.08 if year and str(c_year) == str(year) else 0.0
        score = sim + year_bonus
        if score > best_score:
            best_score = score
            best = {
                "source": "OpenAlex",
                "title": c_title,
                "year": str(c_year) if c_year else "",
                "url": it.get("id", ""),
                "score": score,
            }
    if not best:
        return None
    if author:
        authorships = (items[0].get("authorships") or [])
        first_author = ""
        if authorships:
            first_author = ((authorships[0] or {}).get("author") or {}).get("display_name", "")
        if first_author and normalize_text(first_author) in normalize_text(author):
            best["score"] += 0.02
    return best


def query_semantic_scholar_by_title(title: str, year: str, author: str) -> Optional[Dict[str, str]]:
    if not title:
        return None
    params = {
        "query": title,
        "limit": 5,
        "fields": "title,year,url,authors",
    }
    try:
        resp = requests.get(
            "https://api.semanticscholar.org/graph/v1/paper/search",
            params=params,
            timeout=REQUEST_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code != 200:
            return None
        items = (resp.json() or {}).get("data", []) or []
    except requests.RequestException:
        return None

    nt = normalize_text(title)
    best = None
    best_score = 0.0
    for it in items:
        c_title = it.get("title", "") or ""
        sim = SequenceMatcher(None, nt, normalize_text(c_title)).ratio()
        c_year = it.get("year")
        year_bonus = 0.08 if year and str(c_year) == str(year) else 0.0
        score = sim + year_bonus
        if score > best_score:
            best_score = score
            best = {
                "source": "Semantic Scholar",
                "title": c_title,
                "year": str(c_year) if c_year else "",
                "url": it.get("url", ""),
                "score": score,
            }
    if not best:
        return None
    if author:
        first_author = (((items[0].get("authors") or [{}])[0]) or {}).get("name", "")
        if first_author and normalize_text(first_author) in normalize_text(author):
            best["score"] += 0.02
    return best


def check_one_entry(entry: Dict[str, str]) -> Dict[str, str]:
    title = entry.get("title", "").strip()
    year = re.sub(r"[^\d]", "", entry.get("year", ""))[:4]
    author = entry.get("author", "").strip()
    doi = entry.get("doi", "").strip()
    journal = entry.get("journal", "").strip()
    booktitle = entry.get("booktitle", "").strip()

    evidence = None
    if doi:
        evidence = check_doi_exists(doi)
        if evidence:
            return {
                "status": "exists",
                "confidence": "high",
                "reason": "DOI can be resolved via Crossref.",
                "matched_title": evidence.get("title", ""),
                "matched_year": evidence.get("year", ""),
                "source": evidence.get("source", ""),
                "url": evidence.get("url", ""),
            }

    arxiv_blob = " ".join([entry.get("eprint", ""), entry.get("journal", ""), title])
    evidence = check_arxiv_exists(arxiv_blob)
    if evidence:
        return {
            "status": "exists",
            "confidence": "high",
            "reason": "Found corresponding arXiv record.",
            "matched_title": evidence.get("title", ""),
            "matched_year": evidence.get("year", ""),
            "source": evidence.get("source", ""),
            "url": evidence.get("url", ""),
        }

    # Multi-source fallback: Crossref -> OpenAlex -> Semantic Scholar.
    evidence_candidates: List[Dict[str, str]] = []
    for fn in (query_crossref_by_title, query_openalex_by_title, query_semantic_scholar_by_title):
        ev = fn(title, year, author)
        if ev:
            evidence_candidates.append(ev)

    if evidence_candidates:
        evidence = max(evidence_candidates, key=lambda x: x.get("score", 0.0))
        score = evidence.get("score", 0.0)
        source = evidence.get("source", "external source")
        if score >= 0.88:
            return {
                "status": "exists",
                "confidence": "medium",
                "reason": f"High title similarity found in {source}.",
                "matched_title": evidence.get("title", ""),
                "matched_year": evidence.get("year", ""),
                "source": source,
                "url": evidence.get("url", ""),
            }
        if score >= 0.72:
            return {
                "status": "uncertain",
                "confidence": "low",
                "reason": f"Partial title match found in {source}; manual check recommended.",
                "matched_title": evidence.get("title", ""),
                "matched_year": evidence.get("year", ""),
                "source": source,
                "url": evidence.get("url", ""),
            }

    venue = (journal or booktitle).strip()
    if not title:
        return {
            "status": "suspicious",
            "confidence": "high",
            "reason": "Missing title; cannot validate.",
            "matched_title": "",
            "matched_year": "",
            "source": "",
            "url": "",
        }
    if year and len(year) == 4 and int(year) > 2030:
        return {
            "status": "suspicious",
            "confidence": "medium",
            "reason": "Year looks unrealistic.",
            "matched_title": "",
            "matched_year": "",
            "source": "",
            "url": "",
        }
    return {
        "status": "suspicious",
        "confidence": "medium",
        "reason": f"No reliable match found in external indexes. Venue hint: {venue}" if venue else "No reliable match found in external indexes.",
        "matched_title": "",
        "matched_year": "",
        "source": "",
        "url": "",
    }


def _job_payload(job: Dict) -> Dict:
    return {
        "ok": True,
        "job_id": job["job_id"],
        "stage": job["stage"],
        "done": job["done"],
        "processed": job["processed"],
        "total": job["total"],
        "raw_text": job["raw_text"],
        "cleaned_text": job["cleaned_text"],
        "summary": job["summary"],
        "results": job["results"],
        "logs": job["logs"],
        "errors": job["errors"],
        "created_at": job.get("created_at", ""),
    }


def _load_history():
    global history_items
    if not HISTORY_PATH.exists():
        history_items = []
        return
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            history_items = data
        else:
            history_items = []
    except (json.JSONDecodeError, OSError):
        history_items = []


def _save_history():
    try:
        HISTORY_PATH.write_text(
            json.dumps(history_items[:200], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _add_history_from_job(job: Dict):
    item = {
        "job_id": job["job_id"],
        "created_at": job.get("created_at", ""),
        "summary": job.get("summary", {}),
        "results": job.get("results", []),
        "cleaned_text": job.get("cleaned_text", ""),
        "logs": job.get("logs", []),
        "errors": job.get("errors", []),
        "status_counts": {
            "suspicious": sum(1 for r in job.get("results", []) if r.get("status") == "suspicious"),
            "uncertain": sum(1 for r in job.get("results", []) if r.get("status") == "uncertain"),
            "exists": sum(1 for r in job.get("results", []) if r.get("status") == "exists"),
        },
    }
    with history_lock:
        history_items.insert(0, item)
        del history_items[200:]
        _save_history()


def _update_job(job_id: str, **kwargs):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kwargs)


def _append_job_list(job_id: str, key: str, value):
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id][key].append(value)


def build_result_row(entry: Dict[str, str]) -> Dict[str, str]:
    check = check_one_entry(entry)
    return {
        "cite_key": entry.get("cite_key", ""),
        "entry_type": entry.get("entry_type", ""),
        "title": entry.get("title", ""),
        "year": entry.get("year", ""),
        "status": check["status"],
        "confidence": check["confidence"],
        "reason": check["reason"],
        "matched_title": check["matched_title"],
        "matched_year": check["matched_year"],
        "source": check["source"],
        "url": check["url"],
    }


def run_check_job(job_id: str, raw_text: str):
    try:
        if not raw_text.strip():
            _append_job_list(job_id, "errors", "没有检测到输入内容：请上传 .bib 文件或粘贴 BibTeX 文本。")
            _update_job(job_id, done=True, stage="done")
            return

        cleaned_text = clean_bib_text(raw_text)
        _update_job(job_id, cleaned_text=cleaned_text, stage="cleaned")
        if not cleaned_text:
            _append_job_list(job_id, "errors", "清洗后内容为空：可能只有 @String、注释或分隔符。")
            _update_job(job_id, done=True, stage="done")
            return

        entries = [parse_entry(e) for e in extract_entries(cleaned_text)]
        parse_fail_count = sum(1 for e in entries if e is None)
        entries = [e for e in entries if e is not None]
        if parse_fail_count:
            _append_job_list(job_id, "errors", f"{parse_fail_count} 条内容解析失败（格式可能不完整）。")

        seen_keys = set()
        unique_entries = []
        for e in entries:
            key = e.get("cite_key", "")
            if key and key not in seen_keys:
                unique_entries.append(e)
                seen_keys.add(key)
        if not unique_entries:
            _append_job_list(job_id, "errors", "没有可核验条目：请检查 BibTeX 结构。")
            _update_job(
                job_id,
                done=True,
                stage="done",
                total=0,
                summary={"total": 0, "exists": 0, "uncertain": 0, "suspicious": 0},
            )
            return

        _update_job(job_id, stage="checking", total=len(unique_entries), processed=0)

        exists_count = 0
        uncertain_count = 0
        suspicious_count = 0
        processed = 0
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            future_map = {pool.submit(build_result_row, e): e for e in unique_entries}
            for fut in as_completed(future_map):
                e = future_map[fut]
                processed += 1
                try:
                    row = fut.result()
                    _append_job_list(job_id, "results", row)
                    if row["status"] == "exists":
                        exists_count += 1
                    elif row["status"] == "uncertain":
                        uncertain_count += 1
                    else:
                        suspicious_count += 1
                except Exception as ex:
                    _append_job_list(job_id, "errors", f"条目 {e.get('cite_key', '(no-key)')} 核验出错：{type(ex).__name__}: {ex}")
                _update_job(
                    job_id,
                    processed=processed,
                    summary={
                        "total": len(unique_entries),
                        "exists": exists_count,
                        "uncertain": uncertain_count,
                        "suspicious": suspicious_count,
                    },
                )

        _update_job(job_id, done=True, stage="done")
        with jobs_lock:
            job = jobs.get(job_id)
            if job:
                _add_history_from_job(job)
    except Exception as ex:
        _append_job_list(job_id, "errors", f"任务异常终止：{type(ex).__name__}: {ex}")
        _update_job(job_id, done=True, stage="done")
        with jobs_lock:
            job = jobs.get(job_id)
            if job:
                _add_history_from_job(job)


@app.route("/", methods=["GET"])
def index():
    raw_text = ""
    cleaned_text = ""
    results = []
    summary = {}
    logs: List[str] = []
    errors: List[str] = []

    return render_template(
        "index.html",
        raw_text=raw_text,
        cleaned_text=cleaned_text,
        results=results,
        summary=summary,
        logs=logs,
        errors=errors,
    )


@app.route("/start-check", methods=["POST"])
def start_check():
    pasted = request.form.get("bib_text", "")
    upload_text = read_uploaded_file(request.files.get("bib_file"))
    raw_text = "\n".join([x for x in [pasted, upload_text] if x.strip()])

    job_id = uuid.uuid4().hex
    with jobs_lock:
        jobs[job_id] = {
            "job_id": job_id,
            "stage": "queued",
            "done": False,
            "raw_text": raw_text,
            "cleaned_text": "",
            "processed": 0,
            "total": 0,
            "summary": {"total": 0, "exists": 0, "uncertain": 0, "suspicious": 0},
            "results": [],
            "logs": [],
            "errors": [],
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    t = threading.Thread(target=run_check_job, args=(job_id, raw_text), daemon=True)
    t.start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/progress/<job_id>", methods=["GET"])
def progress(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "job not found"}), 404
        payload = _job_payload(job)
    return jsonify(payload)


@app.route("/history", methods=["GET"])
def history_list():
    q = (request.args.get("q") or "").strip().lower()
    status = (request.args.get("status") or "").strip().lower()
    with history_lock:
        items = list(history_items)

    def match_item(item: Dict) -> bool:
        if status in {"suspicious", "uncertain", "exists"}:
            if item.get("status_counts", {}).get(status, 0) <= 0:
                return False
        if not q:
            return True
        if q in (item.get("job_id", "").lower()):
            return True
        for r in item.get("results", []):
            blob = " ".join(
                [
                    str(r.get("cite_key", "")),
                    str(r.get("title", "")),
                    str(r.get("reason", "")),
                    str(r.get("status", "")),
                ]
            ).lower()
            if q in blob:
                return True
        return False

    filtered = [it for it in items if match_item(it)]
    slim = [
        {
            "job_id": it.get("job_id", ""),
            "created_at": it.get("created_at", ""),
            "summary": it.get("summary", {}),
            "status_counts": it.get("status_counts", {}),
        }
        for it in filtered[:100]
    ]
    return jsonify({"ok": True, "items": slim})


@app.route("/history/<job_id>", methods=["GET"])
def history_detail(job_id: str):
    with history_lock:
        item = next((x for x in history_items if x.get("job_id") == job_id), None)
    if not item:
        return jsonify({"ok": False, "error": "history not found"}), 404
    return jsonify(
        {
            "ok": True,
            "job_id": item.get("job_id", ""),
            "stage": "done",
            "done": True,
            "processed": item.get("summary", {}).get("total", 0),
            "total": item.get("summary", {}).get("total", 0),
            "raw_text": "",
            "cleaned_text": item.get("cleaned_text", ""),
            "summary": item.get("summary", {}),
            "results": item.get("results", []),
            "logs": item.get("logs", []),
            "errors": item.get("errors", []),
            "created_at": item.get("created_at", ""),
        }
    )


if __name__ == "__main__":
    _load_history()
    app.run(host="127.0.0.1", port=5000, debug=True)
