"""GATE-style CBT quiz: FastAPI + SQLite. Run: uvicorn app:app --reload"""
import json, sqlite3, time, secrets
from collections import defaultdict, deque
from contextlib import contextmanager
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

DB, DURATION, NEG_MARK = "quiz.db", 600, 1 / 3   # 10 min, -1/3 for wrong MCQ
app = FastAPI(title="GATE CBT Quiz")

@contextmanager
def db():
    c = sqlite3.connect(DB, isolation_level=None, timeout=10)
    c.row_factory = sqlite3.Row
    try: yield c
    finally: c.close()

# Answers live in their own table and are never selected by any pre-submit endpoint.
SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(id INTEGER PRIMARY KEY, text TEXT, options TEXT);
CREATE TABLE IF NOT EXISTS answer_keys(question_id INTEGER PRIMARY KEY, correct INTEGER, explanation TEXT);
CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, player TEXT, started REAL, deadline REAL,
  status TEXT DEFAULT 'in_progress', score REAL, correct INTEGER, wrong INTEGER, finished REAL, tab_switches INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS responses(attempt_id TEXT, question_id INTEGER, choice INTEGER, marked INTEGER DEFAULT 0,
  visited INTEGER DEFAULT 0, PRIMARY KEY(attempt_id, question_id));
"""
Q = [
 ("Worst-case time complexity of binary search on n sorted items?", ["O(n)", "O(log n)", "O(n log n)", "O(1)"], 1, "Each step halves the search space."),
 ("Which data structure does BFS use?", ["Stack", "Queue", "Heap", "Trie"], 1, "BFS visits nodes level by level, FIFO order."),
 ("Time to build a binary heap from n elements (bottom-up)?", ["O(n log n)", "O(n)", "O(log n)", "O(n²)"], 1, "Sum of sift-down costs converges to O(n)."),
 ("Worst-case time complexity of Quicksort?", ["O(n log n)", "O(n)", "O(n²)", "O(2ⁿ)"], 2, "Worst pivots give n levels of O(n) partitioning."),
 ("Dijkstra's algorithm may fail when the graph has:", ["Dense edges", "Disconnected nodes", "Negative edge weights", "Undirected edges"], 2, "Settled nodes can't be improved only if weights are non-negative."),
 ("A tree with n nodes has how many edges?", ["n+1", "n", "2n", "n-1"], 3, "Connected and acyclic implies n-1 edges."),
 ("Hash table with chaining, load factor α: expected cost of an unsuccessful search?", ["Θ(1+α)", "Θ(α²)", "Θ(log α)", "Θ(n)"], 0, "One hash computation plus scanning a chain of expected length α."),
 ("Solve T(n) = 2T(n/2) + n.", ["Θ(n)", "Θ(n²)", "Θ(n log n)", "Θ(log n)"], 2, "Master theorem case 2."),
 ("Minimum comparisons needed to find the maximum of n elements?", ["n", "n-1", "⌈log n⌉", "2n-2"], 1, "Every non-max element must lose at least once."),
 ("Which problem is classically solved by DP via overlapping subproblems?", ["Binary search", "0/1 Knapsack", "Merge sort", "Kruskal's MST"], 1, "Knapsack subproblems (i, capacity) repeat."),
]
with db() as c:
    c.executescript(SCHEMA)
    if not c.execute("SELECT 1 FROM questions").fetchone():
        for i, (t, o, a, e) in enumerate(Q, 1):
            c.execute("INSERT INTO questions VALUES(?,?,?)", (i, t, json.dumps(o)))
            c.execute("INSERT INTO answer_keys VALUES(?,?,?)", (i, a, e))

# ---- in-memory sliding-window rate limiter (per IP) ----
HITS, LIMIT, WINDOW = defaultdict(deque), 120, 60
@app.middleware("http")
async def rate_limit(req: Request, call_next):
    if req.url.path.startswith("/api"):
        ip, now = req.client.host if req.client else "?", time.time()
        h = HITS[ip]
        while h and now - h[0] > WINDOW: h.popleft()
        if len(h) >= LIMIT: return JSONResponse({"detail": "Too many requests"}, 429)
        h.append(now)
    return await call_next(req)

# ---- helpers ----
def state(c, aid):
    a = c.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
    if not a: raise HTTPException(404, "Attempt not found")
    return a

def finalize(aid):
    """Atomic submit. BEGIN IMMEDIATE takes the write lock (SQLite's analogue of SELECT ... FOR UPDATE),
    so concurrent/duplicate submits serialize and only the first one scores."""
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            a = state(c, aid)
            if a["status"] == "in_progress":
                rows = c.execute("""SELECT r.choice, k.correct FROM answer_keys k
                    LEFT JOIN responses r ON r.question_id=k.question_id AND r.attempt_id=?""", (aid,)).fetchall()
                ok = sum(1 for r in rows if r["choice"] is not None and r["choice"] == r["correct"])
                bad = sum(1 for r in rows if r["choice"] is not None and r["choice"] != r["correct"])
                c.execute("UPDATE attempts SET status='submitted', score=?, correct=?, wrong=?, finished=? WHERE id=?",
                          (round(ok - bad * NEG_MARK, 2), ok, bad, time.time(), aid))
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK"); raise
        a = state(c, aid)
        review = [dict(id=r["id"], text=r["text"], options=json.loads(r["options"]), correct=r["correct"],
                       explanation=r["explanation"], choice=r["choice"]) for r in c.execute(
            """SELECT q.id,q.text,q.options,k.correct,k.explanation,r.choice FROM questions q
               JOIN answer_keys k ON k.question_id=q.id
               LEFT JOIN responses r ON r.question_id=q.id AND r.attempt_id=? ORDER BY q.id""", (aid,))]
        return {"status": "submitted", "score": a["score"], "max": len(Q), "correct": a["correct"],
                "wrong": a["wrong"], "time_taken": round(a["finished"] - a["started"]), "tab_switches": a["tab_switches"], "review": review}

def payload(c, a):
    qs = [dict(id=r["id"], text=r["text"], options=json.loads(r["options"])) for r in c.execute("SELECT * FROM questions ORDER BY id")]
    saved = {r["question_id"]: dict(choice=r["choice"], marked=r["marked"], visited=r["visited"])
             for r in c.execute("SELECT * FROM responses WHERE attempt_id=?", (a["id"],))}
    return {"attempt_id": a["id"], "remaining": max(0, round(a["deadline"] - time.time())), "questions": qs, "saved": saved}

# ---- API ----
class Start(BaseModel): player: str = Field(min_length=1, max_length=24)
class Item(BaseModel):
    question_id: int; choice: Optional[int] = Field(None, ge=0, le=3); marked: bool = False; visited: bool = True
class Save(BaseModel): responses: List[Item]

@app.post("/api/start")
def start(b: Start):
    aid, now = secrets.token_urlsafe(8), time.time()
    with db() as c:
        c.execute("INSERT INTO attempts(id,player,started,deadline) VALUES(?,?,?,?)", (aid, b.player.strip(), now, now + DURATION))
        return payload(c, state(c, aid))

@app.get("/api/attempts/{aid}")      # resume after crash / refresh
def resume(aid: str):
    with db() as c:
        a = state(c, aid)
    if a["status"] != "in_progress" or time.time() > a["deadline"]: return finalize(aid)
    with db() as c: return payload(c, a)

@app.post("/api/attempts/{aid}/save")
def save(aid: str, b: Save):
    with db() as c:
        a = state(c, aid)
    if a["status"] != "in_progress" or time.time() > a["deadline"]:   # server-validated timer
        return JSONResponse(finalize(aid), 409)
    with db() as c:
        for r in b.responses:
            c.execute("""INSERT INTO responses VALUES(?,?,?,?,?) ON CONFLICT(attempt_id,question_id)
                DO UPDATE SET choice=excluded.choice, marked=excluded.marked, visited=excluded.visited""",
                (aid, r.question_id, r.choice, int(r.marked), int(r.visited)))
    return {"saved": len(b.responses), "remaining": max(0, round(a["deadline"] - time.time()))}

@app.post("/api/attempts/{aid}/event")   # lightweight integrity monitoring
def event(aid: str):
    with db() as c:
        c.execute("UPDATE attempts SET tab_switches=tab_switches+1 WHERE id=? AND status='in_progress'", (aid,))
    return {"ok": True}

@app.post("/api/attempts/{aid}/submit")
def submit(aid: str, b: Optional[Save] = None):
    with db() as c: a = state(c, aid)
    if b and a["status"] == "in_progress" and time.time() <= a["deadline"] + 5:   # 5s grace for final flush
        save(aid, b)
    return finalize(aid)

@app.get("/api/leaderboard")
def leaderboard():
    with db() as c:
        return [dict(r) for r in c.execute("""SELECT player, score, correct, wrong, ROUND(finished-started) AS seconds
            FROM attempts WHERE status='submitted' ORDER BY score DESC, seconds ASC LIMIT 10""")]

@app.get("/")
def index(): return FileResponse("static/index.html")
app.mount("/static", StaticFiles(directory="static"), name="static")