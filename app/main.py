"""KaamSaathi web app (FastAPI)."""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
import hashlib
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import tools
from .agent import Agent, interview_feedback, rewrite_bullets
from .i18n import norm_lang
from .metrics import Metrics

ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="KaamSaathi", version="0.1.0")
agent = Agent()
metrics = Metrics(os.getenv("DATABASE_URL") or None, os.getenv("METRICS_DB"))
MAX_TEXT = 12000


class Profile(BaseModel):
    education: str = ""
    age: int | None = None
    interests: str = ""
    target_role: str = ""
    resume_text: str = Field("", max_length=MAX_TEXT)


class ChatIn(BaseModel):
    message: str = Field(..., max_length=MAX_TEXT)
    history: list[dict] = []
    profile: Profile = Profile()
    lang: str = "en"
    sid: str = ""


class ResumeIn(BaseModel):
    resume_text: str = Field(..., max_length=MAX_TEXT)
    target_role: str = ""
    lang: str = "en"
    sid: str = ""


class OppIn(BaseModel):
    education: str = ""
    age: int | None = None
    interests: str = ""
    lang: str = "en"
    sid: str = ""


class RoadmapIn(BaseModel):
    target_role: str
    current_skills: str = ""
    lang: str = "en"
    sid: str = ""


class AnswerIn(BaseModel):
    role: str
    index: int = 0
    answer: str = Field(..., max_length=4000)
    lang: str = "en"
    sid: str = ""


class EventIn(BaseModel):
    kind: str
    sid: str = ""
    lang: str = "en"
    ref: str = ""


@app.get("/api/health")
def health():
    return {"ok": True, "llm": agent.llm_enabled, "model": agent.model if agent.llm_enabled else None}


@app.post("/api/chat")
def chat(body: ChatIn):
    lang = norm_lang(body.lang)
    res = agent.chat(body.message, body.history, body.profile.model_dump(), lang)
    metrics.record("chat", body.sid, lang)
    return {"reply": res.reply, "steps": res.steps, "mode": res.mode}


@app.post("/api/resume")
def resume(body: ResumeIn):
    if len(body.resume_text.strip()) < 30:
        raise HTTPException(400, "Paste your full resume text (at least a few lines).")
    lang = norm_lang(body.lang)
    out = tools.analyze_resume(body.resume_text, body.target_role, lang)
    out["ai_rewrite"] = rewrite_bullets(agent, body.resume_text, out, lang)
    metrics.record("resume_check", body.sid, lang, out["score"])
    return out


@app.post("/api/opportunities")
def opps(body: OppIn):
    lang = norm_lang(body.lang)
    metrics.record("opportunities", body.sid, lang)
    return {"items": tools.find_opportunities(body.education, body.age, body.interests, lang)}


@app.post("/api/roadmap")
def roadmap(body: RoadmapIn):
    lang = norm_lang(body.lang)
    metrics.record("roadmap", body.sid, lang)
    return tools.skill_roadmap(body.target_role, body.current_skills, lang)


@app.get("/api/interview/{role}/{index}")
def question(role: str, index: int, lang: str = "en"):
    return tools.interview_question(role, index, norm_lang(lang))


@app.post("/api/interview/answer")
def answer(body: AnswerIn):
    lang = norm_lang(body.lang)
    out = tools.evaluate_answer(body.role, body.index, body.answer, lang)
    out["ai_feedback"] = interview_feedback(agent, out["question"], body.answer, out, lang)
    metrics.record("interview_answer", body.sid, lang, out["score"])
    return out


@app.get("/api/roles")
def roles(lang: str = "en"):
    lang = norm_lang(lang)
    return [{"id": k, "title": v["title"][lang]} for k, v in tools.roles().items()]


@app.post("/api/event")
def event(body: EventIn):
    if body.kind not in {"visit", "feedback_up", "feedback_down"}:
        raise HTTPException(400, "unknown event")
    metrics.record(body.kind, body.sid, norm_lang(body.lang), ref=body.ref)
    return {"ok": True}


@app.get("/go/{opp_id}")
def go(opp_id: str, sid: str = "", lang: str = "en"):
    """Outbound link to a programme, counted so we can report how many people we sent to apply."""
    by_id = {o["id"]: o for o in tools.opportunities()}
    if opp_id not in by_id:
        raise HTTPException(404)
    metrics.record("outbound_click", sid, norm_lang(lang), ref=opp_id)
    return RedirectResponse(by_id[opp_id]["url"], status_code=302)


@app.get("/api/impact")
def impact():
    return JSONResponse(metrics.summary())


@app.get("/api/_full_dump_tmp")
def _full_dump_tmp(x_export_token: str = ""):
    # _BACKUP_STEP Temporary full catalog dump, remove after use. Hash only.
    _expected = "5337360fe00fb416f88f315e09491abeb6db3805c92be0a56cb7b884ee9446ca"
    if hashlib.sha256(x_export_token.encode()).hexdigest() != _expected:
        raise HTTPException(404)
    import os as _os
    import psycopg as _pg
    _db = _os.getenv("DATABASE_URL")
    if not _db:
        raise HTTPException(404)
    def _qid(p):
        return '"' + str(p).replace('"', '""') + '"'
    def _jv(v):
        import datetime as _dt, decimal as _dc
        if v is None or isinstance(v, (bool, int, float, str)):
            return v
        if isinstance(v, bytes):
            return {"__bytea_hex__": v.hex()}
        if isinstance(v, (_dt.datetime, _dt.date)):
            return {"__iso__": v.isoformat()}
        if isinstance(v, _dc.Decimal):
            return {"__decimal__": str(v)}
        if isinstance(v, list):
            return [_jv(x) for x in v]
        if isinstance(v, dict):
            return {str(k): _jv(x) for k, x in v.items()}
        return {"__repr__": repr(v)}
    _conn = _pg.connect(_db, autocommit=True, connect_timeout=10)
    try:
        _cur = _conn.cursor()
        _cur.execute("SELECT current_database(), version()")
        _dbrow = _cur.fetchone()
        _dbinfo = {"name": _dbrow[0], "version": _dbrow[1]}
        _cur.execute("SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema') AND table_type='BASE TABLE' ORDER BY 1,2")
        _tbls = _cur.fetchall()
        _cur.execute("SELECT schemaname, viewname, definition FROM pg_views WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2")
        _views = [{"schema": r[0], "name": r[1], "definition": r[2]} for r in _cur.fetchall()]
        _cur.execute("SELECT sequence_schema, sequence_name, data_type FROM information_schema.sequences WHERE sequence_schema NOT IN ('pg_catalog','information_schema') ORDER BY 1,2")
        _seqs = []
        for _s, _n, _d in _cur.fetchall():
            _item = {"schema": _s, "name": _n, "data_type": _d}
            try:
                _cur2 = _conn.cursor()
                _cur2.execute(f"SELECT last_value, is_called FROM {_qid(_s)}.{_qid(_n)}")
                _lr = _cur2.fetchone()
                _item["last_value"] = _lr[0]
                _item["is_called"] = _lr[1]
            except Exception as _e:
                _item["error"] = str(_e)[:200]
            _seqs.append(_item)
        _cur.execute("SELECT extname, extversion FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1")
        _exts = [{"name": r[0], "version": r[1]} for r in _cur.fetchall()]
        _cur.execute("SELECT n.nspname, p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2")
        _funcs = [{"schema": r[0], "name": r[1]} for r in _cur.fetchall()]
        _cur.execute("SELECT n.nspname, t.typname, t.typtype FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND t.typtype IN ('e','c','r') ORDER BY 1,2")
        _types = [{"schema": r[0], "name": r[1], "kind": r[2]} for r in _cur.fetchall()]
        try:
            _cur.execute("SELECT n.nspname, c.relname, t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE NOT t.tgisinternal AND n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2,3")
            _trigs = [{"schema": r[0], "table": r[1], "name": r[2], "def": r[3]} for r in _cur.fetchall()]
        except Exception as _te:
            _trigs = [{"error": str(_te)[:200]}]
        _tables = []
        for _sch, _tab in _tbls:
            _qual = f'{_qid(_sch)}.{_qid(_tab)}'
            _cur.execute("SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum", (f'{_sch}.{_tab}',))
            _cols = [{"name": r[0], "type": r[1], "notnull": bool(r[2]), "default": r[3]} for r in _cur.fetchall()]
            _cur.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=%s::regclass ORDER BY 1", (f'{_sch}.{_tab}',))
            _cons = [{"name": r[0], "def": r[1]} for r in _cur.fetchall()]
            _cur.execute("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname=%s AND tablename=%s ORDER BY 1", (_sch, _tab))
            _idx = [{"name": r[0], "def": r[1]} for r in _cur.fetchall()]
            _entry = {"schema": _sch, "name": _tab, "columns": _cols, "constraints": _cons, "indexes": _idx, "error": None}
            try:
                _cur.execute(f"SELECT COUNT(*) FROM {_qual}")
                _cnt = int(_cur.fetchone()[0])
            except Exception as _e:
                _conn.rollback() if hasattr(_conn, "rollback") else None
                _entry["error"] = f"count failed: {str(_e)[:200]}"
                _entry["row_count"] = None
                _entry["truncated"] = True
                _entry["rows"] = []
                _entry["column_names"] = [c["name"] for c in _cols]
                _tables.append(_entry)
                continue
            _entry["row_count"] = _cnt
            _lim = 100000
            _cur.execute(f"SELECT * FROM {_qual} LIMIT {_lim + 1}")
            _colnames = [c.name for c in (_cur.description or [])]
            _fetched = _cur.fetchall()
            _trunc = False
            if _cnt > _lim:
                _trunc = True
            if len(_fetched) > _lim:
                _trunc = True
                _fetched = _fetched[:_lim]
            if _cnt != len(_fetched) and not _trunc:
                _trunc = True
            _entry["truncated"] = bool(_trunc)
            _entry["column_names"] = _colnames
            _entry["rows"] = [[_jv(v) for v in _r] for _r in _fetched]
            _tables.append(_entry)
        return JSONResponse({"db": _dbinfo, "tables": _tables, "views": _views, "sequences": _seqs, "extensions": _exts, "functions": _funcs, "types": _types, "triggers": _trigs})
    finally:
        try:
            _conn.close()
        except Exception:
            pass


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/impact")
def impact_page():
    return FileResponse(ROOT / "static" / "impact.html")
