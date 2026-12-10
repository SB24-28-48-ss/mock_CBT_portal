# GATE Mock CBT Portal

A GATE-style computer-based test: question palette, server-validated timer, auto-save with resume, negative marking and a leaderboard. FastAPI backend, vanilla JavaScript frontend. SQLite for local development, Postgres in production.

## Features

- **Server-validated timer.** The deadline lives in the database. Saves after the deadline are rejected; the final submit is accepted up to 5 seconds late so the last answers aren't lost to network latency.
- **Auto-save and resume.** Answers are saved every 2 seconds; a refresh or crash resumes the same attempt.
- **Atomic submission.** The attempt row is locked (`BEGIN IMMEDIATE` on SQLite, `SELECT ... FOR UPDATE` on Postgres), so duplicate submits score exactly once.
- **Protected answer key.** Answers live in a separate table that no pre-submit endpoint reads.
- **Contest mode.** Each name can have one ranked attempt; the answer key and per-question review stay hidden until a release time you choose. Question order and option order are shuffled per attempt, and the test can draw a random subset from a larger bank.
- **Rate limiting** stored in the database (works across serverless instances), keyed on the real client IP behind Vercel or a trusted proxy, with a stricter limit on starting tests.
- Tab-switch tracking, negative marking (−⅓), leaderboard.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app:app --reload
```

Open http://127.0.0.1:8000. A `quiz.db` SQLite file is created automatically (it is git-ignored).

Run the tests with `python tests/test_app.py`.

## Deploy to Vercel

1. Push this repo to GitHub and import it at https://vercel.com/new. Vercel detects FastAPI from `app.py`; no build settings are needed.
2. In the project, open **Storage → Create Database** and add a Postgres database (e.g. Neon). This sets `DATABASE_URL` for the project. Tables are created on the first request.
3. Optionally set the environment variables below, then redeploy.

SQLite cannot be used on Vercel: the filesystem is read-only and every instance is temporary. The app refuses to start on Vercel without `DATABASE_URL`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` / `POSTGRES_URL` | unset (SQLite) | Postgres connection string |
| `ANSWER_KEY_RELEASE` | unset | ISO time, e.g. `2026-12-20T18:00:00+05:30`. Unset = practice mode (review shown immediately, no leaderboard). Set = contest: first attempt per name is ranked and review is hidden until this time; afterwards the leaderboard is final. |
| `QUESTIONS_PER_TEST` | `0` (whole bank) | Draw this many random questions from `questions.json` per attempt |
| `TEST_DURATION_SECONDS` | `600` | Test length |
| `API_RATE_LIMIT` | `120` | API requests per IP per minute |
| `START_RATE_LIMIT` | `20` | Tests started per IP per hour |
| `TRUSTED_PROXY_HOPS` | `0` | Off Vercel, behind your own reverse proxy: number of trusted proxies appending to `X-Forwarded-For` |

## Editing questions

Questions live in `questions.json` (`id`, `text`, `options`, `answer` as a 0-based index, `explanation`). Changes are applied on the next start. Keep each `id` stable once attempts exist.

## Limits of the anti-cheating measures

There is no login, so one person can still create several names. Withholding the answer key, limiting test starts per IP and drawing from a bank larger than the test make that slow and unreliable, but only real accounts (e.g. Google sign-in) make it impossible.

## Tech stack

Python 3.12 · FastAPI · Uvicorn · SQLite / Postgres (psycopg 3) · Vanilla JavaScript

## License

MIT, see `LICENSE`.
