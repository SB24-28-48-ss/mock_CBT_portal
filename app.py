"""GATE-style CBT quiz.

FastAPI + SQLite locally, FastAPI + Postgres in production (Vercel).
Run locally:  uvicorn app:app --reload
"""
import hashlib, json, os, random, secrets, sqlite3, time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).parent

# ---------------------------------------------------------------- config ----
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")
PG = bool(DATABASE_URL)
SQLITE_PATH = os.getenv("SQLITE_PATH", str(ROOT / "quiz.db"))
DURATION = int(os.getenv("TEST_DURATION_SECONDS", "600"))
NEG_MARK = 1 / 3
SUBMIT_GRACE = 5                                     # seconds the final submit may arrive late
PER_TEST = int(os.getenv("QUESTIONS_PER_TEST", "0"))  # 0 = use the whole bank
API_LIMIT, API_WINDOW = int(os.getenv("API_RATE_LIMIT", "120")), 60
START_LIMIT, START_WINDOW = int(os.getenv("START_RATE_LIMIT", "20")), 3600
TRUSTED_PROXY_HOPS = int(os.getenv("TRUSTED_PROXY_HOPS", "0"))
ON_VERCEL = bool(os.getenv("VERCEL"))


def _parse_release(v: Optional[str]) -> Optional[float]:
    """ANSWER_KEY_RELEASE, e.g. 2026-12-20T18:00:00+05:30. No offset means UTC."""
    if not v:
        return None
    dt = datetime.fromisoformat(v)
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


RELEASE_AT = _parse_release(os.getenv("ANSWER_KEY_RELEASE"))

if ON_VERCEL and not PG:
    raise RuntimeError("On Vercel the filesystem is read-only and not persistent: "
                       "connect a Postgres database so DATABASE_URL is set.")

# ------------------------------------------------------------- database ----
if PG:
    import psycopg
    from psycopg.rows import dict_row
    INTEGRITY_ERRORS = (psycopg.IntegrityError,)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
FOR_UPDATE = " FOR UPDATE" if PG else ""


class Conn:
    """Thin wrapper so the same SQL (with ? placeholders) runs on SQLite and Postgres."""

    def __init__(self):
        if PG:
            # prepare_threshold=None keeps it compatible with pooled (pgbouncer) URLs.
            self.raw = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row,
                                       prepare_threshold=None)
        else:
            self.raw = sqlite3.connect(SQLITE_PATH, isolation_level=None, timeout=10)
            self.raw.row_factory = sqlite3.Row

    def x(self, sql, params=()):
        return self.raw.execute(sql.replace("?", "%s") if PG else sql, params)

    def one(self, sql, params=()):
        return self.x(sql, params).fetchone()

    def all(self, sql, params=()):
        return self.x(sql, params).fetchall()

    @contextmanager
    def tx(self):
        """SQLite: BEGIN IMMEDIATE takes the write lock up front.
        Postgres: a normal transaction; callers lock rows with SELECT ... FOR UPDATE."""
        if PG:
            with self.raw.transaction():
                yield
            return
        self.x("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.x("ROLLBACK")
            raise
        self.x("COMMIT")


@contextmanager
def db():
    c = Conn()
    try:
        yield c
    finally:
        c.raw.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(id INTEGER PRIMARY KEY, text TEXT NOT NULL, options TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answer_keys(question_id INTEGER PRIMARY KEY, correct INTEGER NOT NULL, explanation TEXT);
CREATE TABLE IF NOT EXISTS players(name_key TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL, created REAL);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, player_key TEXT NOT NULL, player TEXT NOT NULL,
  layout TEXT NOT NULL, ranked INTEGER NOT NULL DEFAULT 0, started REAL NOT NULL, deadline REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'in_progress', score REAL, correct INTEGER, wrong INTEGER, finished REAL,
  tab_switches INTEGER NOT NULL DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS one_ranked_attempt_per_player ON attempts(player_key) WHERE ranked = 1;
CREATE INDEX IF NOT EXISTS attempts_status_deadline ON attempts(status, deadline);
CREATE TABLE IF NOT EXISTS responses(attempt_id TEXT NOT NULL, question_id INTEGER NOT NULL, choice INTEGER,
  marked INTEGER NOT NULL DEFAULT 0, visited INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(attempt_id, question_id));
CREATE TABLE IF NOT EXISTS rate_limits(k TEXT PRIMARY KEY, win INTEGER NOT NULL, hits INTEGER NOT NULL);
"""
if PG:
    SCHEMA = SCHEMA.replace(" REAL", " DOUBLE PRECISION")

BANK = json.loads((ROOT / "questions.json").read_text(encoding="utf-8"))

with db() as c:
    with c.tx():
        for stmt in filter(str.strip, SCHEMA.split(";")):
            c.x(stmt)
        # questions.json is the source of truth: upsert so edits are picked up on the next cold start.
        for q in BANK:
            c.x("""INSERT INTO questions(id,text,options) VALUES(?,?,?) ON CONFLICT(id)
                   DO UPDATE SET text=excluded.text, options=excluded.options""",
                (q["id"], q["text"], json.dumps(q["options"], ensure_ascii=False)))
            c.x("""INSERT INTO answer_keys(question_id,correct,explanation) VALUES(?,?,?) ON CONFLICT(question_id)
                   DO UPDATE SET correct=excluded.correct, explanation=excluded.explanation""",
                (q["id"], q["answer"], q["explanation"]))

app = FastAPI(title="GATE CBT Quiz")

# ---------------------------------------------------------- rate limits ----
def client_ip(req: Request) -> str:
    if ON_VERCEL:
        # Vercel sets these itself and overwrites any value the client sent.
        ip = req.headers.get("x-real-ip") or req.headers.get("x-forwarded-for", "").split(",")[0]
        if ip.strip():
            return ip.strip()
    elif TRUSTED_PROXY_HOPS:
        # Only trust the entry our own proxy appended; anything to its left is client-controlled.
        chain = [p.strip() for p in req.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(chain) >= TRUSTED_PROXY_HOPS:
            return chain[-TRUSTED_PROXY_HOPS]
    return req.client.host if req.client else "unknown"


def hit(key: str, limit: int, window: int) -> bool:
    """Fixed-window counter stored in the database, so it is shared by every server instance."""
    win = int(time.time()) // window
    with db() as c:
        r = c.one("""INSERT INTO rate_limits(k,win,hits) VALUES(?,?,1) ON CONFLICT(k) DO UPDATE
                     SET hits = CASE WHEN rate_limits.win = excluded.win THEN rate_limits.hits + 1 ELSE 1 END,
                         win = excluded.win
                     RETURNING hits""", (key, win))
    return r["hits"] <= limit


@app.middleware("http")
async def rate_limit(req: Request, call_next):
    if req.url.path.startswith("/api"):
        ip = client_ip(req)
        ok = await run_in_threadpool(hit, f"api:{ip}", API_LIMIT, API_WINDOW)
        if ok and req.url.path == "/api/start" and req.method == "POST":
            ok = await run_in_threadpool(hit, f"start:{ip}", START_LIMIT, START_WINDOW)
        if not ok:
            return JSONResponse({"detail": "Too many requests, slow down."}, 429)
    return await call_next(req)

# -------------------------------------------------------------- helpers ----
def contest_open(at: Optional[float] = None) -> bool:
    return RELEASE_AT is not None and (at or time.time()) < RELEASE_AT


def answers_revealed() -> bool:
    return not contest_open()


def token_hash(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


def state(c, aid, lock=False):
    a = c.one("SELECT * FROM attempts WHERE id=?" + (FOR_UPDATE if lock else ""), (aid,))
    if not a:
        raise HTTPException(404, "Attempt not found")
    return a


def layout(a):
    """[[question_id, [original option index shown at position 0, 1, ...]], ...] in display order."""
    return json.loads(a["layout"])


def bank_rows(c):
    return {r["id"]: r for r in c.all(
        "SELECT q.id, q.text, q.options, k.correct, k.explanation FROM questions q "
        "JOIN answer_keys k ON k.question_id = q.id")}


def write_responses(c, a, items, strict=True):
    """Client sends option positions as displayed; store the original option index."""
    perms = {qid: perm for qid, perm in layout(a)}
    for r in items:
        perm = perms.get(r.question_id)
        if perm is None or (r.choice is not None and r.choice >= len(perm)):
            if strict:
                raise HTTPException(422, "Response does not match this attempt")
            continue
        c.x("""INSERT INTO responses(attempt_id,question_id,choice,marked,visited) VALUES(?,?,?,?,?)
               ON CONFLICT(attempt_id,question_id)
               DO UPDATE SET choice=excluded.choice, marked=excluded.marked, visited=excluded.visited""",
            (a["id"], r.question_id, None if r.choice is None else perm[r.choice], int(r.marked), int(r.visited)))


def score(c, a, now):
    keys = {r["question_id"]: r["correct"] for r in c.all("SELECT question_id, correct FROM answer_keys")}
    resp = {r["question_id"]: r["choice"] for r in
            c.all("SELECT question_id, choice FROM responses WHERE attempt_id=?", (a["id"],))}
    picked = [(resp.get(qid), keys[qid]) for qid, _ in layout(a)]
    ok = sum(1 for ch, k in picked if ch is not None and ch == k)
    bad = sum(1 for ch, k in picked if ch is not None and ch != k)
    c.x("UPDATE attempts SET status='submitted', score=?, correct=?, wrong=?, finished=? WHERE id=?",
        (round(ok - bad * NEG_MARK, 2), ok, bad, min(now, a["deadline"]), a["id"]))


def result(c, a):
    lay = layout(a)
    out = {"status": "submitted", "score": a["score"], "max": len(lay), "correct": a["correct"],
           "wrong": a["wrong"], "time_taken": round(a["finished"] - a["started"]),
           "tab_switches": a["tab_switches"], "ranked": bool(a["ranked"]),
           "review": None, "review_available_at": None}
    if not answers_revealed():
        out["review_available_at"] = RELEASE_AT       # key is withheld while the contest is open
        return out
    bank = bank_rows(c)
    resp = {r["question_id"]: r["choice"] for r in
            c.all("SELECT question_id, choice FROM responses WHERE attempt_id=?", (a["id"],))}
    out["review"] = [{
        "id": qid, "text": bank[qid]["text"],
        "options": [json.loads(bank[qid]["options"])[i] for i in perm],
        "correct": perm.index(bank[qid]["correct"]),
        "choice": None if resp.get(qid) is None else perm.index(resp[qid]),
        "explanation": bank[qid]["explanation"]} for qid, perm in lay]
    return out


def finalize(aid, items=None):
    """Atomic submit. The attempt row is locked (BEGIN IMMEDIATE / FOR UPDATE) so duplicate submits
    serialize and only the first scores. The final answers sent with submit are written inside the
    same transaction, and accepted up to SUBMIT_GRACE seconds past the deadline."""
    with db() as c:
        with c.tx():
            a = state(c, aid, lock=True)
            if a["status"] == "in_progress":
                now = time.time()
                if items and now <= a["deadline"] + SUBMIT_GRACE:
                    write_responses(c, a, items, strict=False)
                score(c, a, now)
        return result(c, state(c, aid))


def payload(c, a):
    bank = bank_rows(c)
    lay = layout(a)
    perms = {qid: perm for qid, perm in lay}
    saved = {}
    for r in c.all("SELECT * FROM responses WHERE attempt_id=?", (a["id"],)):
        perm = perms.get(r["question_id"])
        if perm is not None:
            saved[r["question_id"]] = {"choice": None if r["choice"] is None else perm.index(r["choice"]),
                                       "marked": r["marked"], "visited": r["visited"]}
    return {"attempt_id": a["id"], "player": a["player"], "ranked": bool(a["ranked"]),
            "remaining": max(0, round(a["deadline"] - time.time())),
            "questions": [{"id": qid, "text": bank[qid]["text"],
                           "options": [json.loads(bank[qid]["options"])[i] for i in perm]} for qid, perm in lay],
            "saved": saved}

# ------------------------------------------------------------------ API ----
class Start(BaseModel):
    player: str = Field(min_length=1, max_length=24)
    player_token: Optional[str] = Field(None, max_length=100)


class Item(BaseModel):
    question_id: int
    choice: Optional[int] = Field(None, ge=0)
    marked: bool = False
    visited: bool = True


class Save(BaseModel):
    responses: List[Item] = Field(max_length=500)


@app.get("/api/info")
def info():
    n = PER_TEST if 0 < PER_TEST < len(BANK) else len(BANK)
    return {"questions": n, "duration": DURATION, "neg_mark": NEG_MARK,
            "mode": "practice" if RELEASE_AT is None else ("contest" if contest_open() else "closed"),
            "release_at": RELEASE_AT}


@app.post("/api/start")
def start(b: Start):
    name = " ".join(b.player.split())
    if not name:
        raise HTTPException(422, "Enter a name")
    key, now = name.casefold(), time.time()
    with db() as c:
        token = b.player_token
        p = c.one("SELECT * FROM players WHERE name_key=?", (key,))
        if p is None:                              # first use of this name: claim it
            token = secrets.token_urlsafe(24)
            c.x("INSERT INTO players(name_key,name,token_hash,created) VALUES(?,?,?,?) ON CONFLICT(name_key) DO NOTHING",
                (key, name, token_hash(token), now))
            p = c.one("SELECT * FROM players WHERE name_key=?", (key,))
        if not token or not secrets.compare_digest(p["token_hash"], token_hash(token)):
            raise HTTPException(409, "That name is already taken. Pick another, or use the browser you first used it on.")

        rng = random.SystemRandom()
        n = PER_TEST if 0 < PER_TEST < len(BANK) else len(BANK)
        lay = [[q["id"], rng.sample(range(len(q["options"])), len(q["options"]))] for q in rng.sample(BANK, n)]
        # Ranked only if the whole attempt finishes before the answer key is released.
        ranked = contest_open(now + DURATION + SUBMIT_GRACE)
        aid = secrets.token_urlsafe(16)
        row = (aid, key, p["name"], json.dumps(lay), now, now + DURATION)
        sql = "INSERT INTO attempts(id,player_key,player,layout,ranked,started,deadline) VALUES(?,?,?,?,?,?,?)"
        try:
            c.x(sql, row[:4] + (int(ranked),) + row[4:])
        except INTEGRITY_ERRORS:                   # player already has a ranked attempt → practice
            c.x(sql, row[:4] + (0,) + row[4:])
        out = payload(c, state(c, aid))
    out["player_token"] = token
    return out


@app.get("/api/attempts/{aid}")                   # resume after crash / refresh
def resume(aid: str):
    with db() as c:
        a = state(c, aid)
        if a["status"] == "in_progress" and time.time() <= a["deadline"]:
            return payload(c, a)
    return finalize(aid)


@app.post("/api/attempts/{aid}/save")
def save(aid: str, b: Save):
    with db() as c:
        with c.tx():                               # lock so a save can't land after scoring
            a = state(c, aid, lock=True)
            live = a["status"] == "in_progress" and time.time() <= a["deadline"]
            if live:
                write_responses(c, a, b.responses)
        if live:
            return {"saved": len(b.responses), "remaining": max(0, round(a["deadline"] - time.time()))}
    return JSONResponse(finalize(aid), 409)


@app.post("/api/attempts/{aid}/event")             # lightweight integrity monitoring
def event(aid: str):
    with db() as c:
        c.x("UPDATE attempts SET tab_switches=tab_switches+1 WHERE id=? AND status='in_progress'", (aid,))
    return {"ok": True}


@app.post("/api/attempts/{aid}/submit")
def submit(aid: str, b: Optional[Save] = None):
    return finalize(aid, b.responses if b else None)


@app.get("/api/leaderboard")
def leaderboard():
    if RELEASE_AT is None:
        return {"mode": "practice", "release_at": None, "entries": []}
    with db() as c:                                # score abandoned ranked attempts so they show up
        stale = c.all("SELECT id FROM attempts WHERE status='in_progress' AND ranked=1 AND deadline < ? LIMIT 25",
                      (time.time() - SUBMIT_GRACE,))
    for r in stale:
        finalize(r["id"])
    with db() as c:
        rows = c.all("""SELECT player, score, correct, wrong, ROUND(finished - started) AS seconds FROM attempts
                        WHERE ranked=1 AND status='submitted' ORDER BY score DESC, seconds ASC LIMIT 10""")
    return {"mode": "contest" if contest_open() else "closed", "release_at": RELEASE_AT,
            "entries": [dict(r) for r in rows]}


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
