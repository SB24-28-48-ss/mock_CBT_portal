import importlib, os, sys, time, tempfile, threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
def load(**env):
    for k in ["ANSWER_KEY_RELEASE","TEST_DURATION_SECONDS","START_RATE_LIMIT","TRUSTED_PROXY_HOPS"]: os.environ.pop(k, None)
    os.environ["SQLITE_PATH"] = tempfile.mktemp(suffix=".db")
    os.environ.update(env)
    import app; importlib.reload(app)
    from fastapi.testclient import TestClient
    return app, TestClient(app.app)

# 1. grace: answers sent with a late submit are kept
app, c = load(TEST_DURATION_SECONDS="2")
d = c.post("/api/start", json={"player": "alice"}).json()
q = d["questions"][0]; right = None
key = {x["id"]: x["answer"] for x in app.BANK}
perm_choice = [i for i, o in enumerate(q["options"]) if o == next(b for b in app.BANK if b["id"]==q["id"])["options"][key[q["id"]]]][0]
time.sleep(3)   # past deadline, inside 5s grace
r = c.post(f"/api/attempts/{d['attempt_id']}/submit", json={"responses":[{"question_id":q["id"],"choice":perm_choice}]}).json()
assert r["correct"] == 1 and r["review"] is not None, r
print("grace OK, practice review shown, score", r["score"], "time", r["time_taken"])
# late save is rejected and doesn't change score
s = c.post(f"/api/attempts/{d['attempt_id']}/save", json={"responses":[]})
assert s.status_code == 409 and s.json()["correct"] == 1

# 2. contest mode: answers hidden, one ranked attempt, name claim
rel = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time()+3600))
app, c = load(ANSWER_KEY_RELEASE=rel)
d1 = c.post("/api/start", json={"player": "Bob"}).json(); assert d1["ranked"]
r = c.post(f"/api/attempts/{d1['attempt_id']}/submit", json={"responses":[]}).json()
assert r["review"] is None and r["review_available_at"], r
steal = c.post("/api/start", json={"player": "bob"}); assert steal.status_code == 409, steal.text
d2 = c.post("/api/start", json={"player": "bob", "player_token": d1["player_token"]}).json()
assert d2["ranked"] is False
lb = c.get("/api/leaderboard").json(); assert len(lb["entries"]) == 1 and lb["mode"] == "contest", lb
print("contest OK:", lb)

# 3. duplicate concurrent submits score once; options shuffled consistently
app, c = load()
d = c.post("/api/start", json={"player": "carol"}).json()
aid = d["attempt_id"]
c.post(f"/api/attempts/{aid}/save", json={"responses":[{"question_id":q["id"],"choice":0} for q in d["questions"]]})
res = []
ts = [threading.Thread(target=lambda: res.append(c.post(f"/api/attempts/{aid}/submit").json())) for _ in range(8)]
[t.start() for t in ts]; [t.join() for t in ts]
assert len({(x["score"], x["correct"]) for x in res}) == 1
rv = res[0]["review"]
assert sum(1 for x in rv if x["choice"] == x["correct"]) == res[0]["correct"]
print("concurrency OK", res[0]["score"])

# 4. rate limit per IP via trusted proxy header
app, c = load(START_RATE_LIMIT="2", TRUSTED_PROXY_HOPS="1")
codes = [c.post("/api/start", json={"player": f"p{i}"}, headers={"x-forwarded-for": "9.9.9.9, 1.1.1.1"}).status_code for i in range(3)]
other = c.post("/api/start", json={"player": "z"}, headers={"x-forwarded-for": "2.2.2.2"}).status_code
assert codes == [200, 200, 429] and other == 200, (codes, other)
print("rate limit OK")
