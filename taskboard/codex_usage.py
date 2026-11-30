"""Accumulate local Codex model-usage receipts without retaining chat content."""
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

if __package__:
    from .codex_activity import THREAD_ID
else:
    from codex_activity import THREAD_ID


MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,95}")
RECEIPT_BATCH = 100
MODEL_SAMPLE_LIMIT = 256
PEAK_WINDOW_SECONDS = 60
PEAK_STEP = 20
PEAK_POINTS = 60
# OpenAI Standard USD per million tokens, expressed as nanodollars per token.
# https://developers.openai.com/api/docs/pricing
API_RATES = {
    "gpt-6.2-astra": (8000, 400, 10000, 40000),
    "gpt-6.2-sol": (2000, 100, 2500, 10000),
}
LONG_CONTEXT = 272_000
# March 1, 2027 at 00:00 Pacific (08:00 UTC), per the GPT-6.2 API pricing schedule.
ULTRAFAST_LIST_PRICE_START = datetime.fromisoformat("2027-03-01T08:00:00+00:00").timestamp()
CALLS = {"function_call", "custom_tool_call", "local_shell_call", "mcp_tool_call"}
OUTPUTS = {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "mcp_tool_call_output"}
DISCONTINUITIES = {"task_started", "task_complete", "turn_aborted", "stream_error", "error", "user_message",
                   "thread_settings_applied"}
MARKERS = tuple(f'"{name}"'.encode() for name in
                CALLS | OUTPUTS | DISCONTINUITIES | {"turn_context", "token_usage_record", "model_reroute", "message"})
SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    since INTEGER NOT NULL, fingerprint TEXT NOT NULL, appeared REAL NOT NULL,
    model TEXT NOT NULL, tokens INTEGER NOT NULL, output_sample INTEGER NOT NULL, seconds REAL NOT NULL,
    PRIMARY KEY(since, fingerprint)
);
CREATE INDEX IF NOT EXISTS receipts_recent_tps ON receipts(since, appeared) WHERE seconds > 0;
CREATE TABLE IF NOT EXISTS cursors (
    since INTEGER NOT NULL, path TEXT NOT NULL, identity TEXT NOT NULL, offset INTEGER NOT NULL,
    state TEXT NOT NULL, PRIMARY KEY(since, path)
);
CREATE TABLE IF NOT EXISTS model_totals (
    since INTEGER NOT NULL, model TEXT NOT NULL, calls INTEGER NOT NULL, tokens INTEGER NOT NULL,
    output_sample INTEGER NOT NULL, seconds REAL NOT NULL,
    PRIMARY KEY(since, model)
);
CREATE TABLE IF NOT EXISTS task_receipt_outbox (
    fingerprint TEXT PRIMARY KEY, session TEXT NOT NULL, appeared REAL NOT NULL, tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS task_receipt_outbox_by_time ON task_receipt_outbox(appeared);
CREATE TABLE IF NOT EXISTS api_receipts (
    since INTEGER NOT NULL, fingerprint TEXT NOT NULL, tokens INTEGER NOT NULL, nanos INTEGER NOT NULL,
    PRIMARY KEY(since,fingerprint)
);
CREATE TABLE IF NOT EXISTS api_totals (
    since INTEGER PRIMARY KEY, tokens INTEGER NOT NULL, nanos INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS api_replays (since INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS api_speed_replays (since INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS api_speed_receipts (
    since INTEGER NOT NULL, fingerprint TEXT NOT NULL, model TEXT NOT NULL, tier TEXT NOT NULL,
    extra INTEGER NOT NULL, evidence INTEGER NOT NULL,
    PRIMARY KEY(since,fingerprint)
);
CREATE TABLE IF NOT EXISTS api_speed_totals (since INTEGER PRIMARY KEY, extra INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS model_speed_totals (since INTEGER NOT NULL, model TEXT NOT NULL, tier TEXT NOT NULL,
    calls INTEGER NOT NULL, PRIMARY KEY(since,model,tier));
CREATE TRIGGER IF NOT EXISTS sum_speed_receipts AFTER INSERT ON api_speed_receipts BEGIN
    INSERT INTO api_speed_totals VALUES(new.since,new.extra)
    ON CONFLICT(since) DO UPDATE SET extra=extra+new.extra;
    INSERT INTO model_speed_totals VALUES(new.since,new.model,new.tier,1)
    ON CONFLICT(since,model,tier) DO UPDATE SET calls=calls+1;
END;
CREATE TRIGGER IF NOT EXISTS revise_speed_tier AFTER UPDATE OF tier ON api_speed_receipts WHEN new.tier!=old.tier BEGIN
    UPDATE model_speed_totals SET calls=calls-1 WHERE since=old.since AND model=old.model AND tier=old.tier;
    INSERT INTO model_speed_totals VALUES(new.since,new.model,new.tier,1)
    ON CONFLICT(since,model,tier) DO UPDATE SET calls=calls+1;
END;
CREATE TRIGGER IF NOT EXISTS revise_speed_receipt AFTER UPDATE OF extra ON api_speed_receipts BEGIN
    UPDATE api_speed_totals SET extra=extra+new.extra-old.extra WHERE since=new.since;
END;
CREATE TRIGGER IF NOT EXISTS sum_api_receipts AFTER INSERT ON api_receipts BEGIN
    INSERT INTO api_totals VALUES (new.since,new.tokens,new.nanos)
    ON CONFLICT(since) DO UPDATE SET tokens=tokens+new.tokens,nanos=nanos+new.nanos;
END;
CREATE TRIGGER IF NOT EXISTS sum_receipts AFTER INSERT ON receipts BEGIN
    INSERT INTO model_totals VALUES (new.since,new.model,1,new.tokens,new.output_sample,new.seconds)
    ON CONFLICT(since,model) DO UPDATE SET calls=calls+1, tokens=tokens+new.tokens,
        output_sample=output_sample+new.output_sample, seconds=seconds+new.seconds;
END;
"""


def session_fingerprint(thread):
    if isinstance(thread, str) and THREAD_ID.fullmatch(thread):
        return hashlib.sha256(thread.lower().encode("ascii")).hexdigest()
    return None


def root_session(thread, parents):
    visited = set()
    while isinstance(thread, str) and thread in parents:
        if thread in visited:
            return None
        visited.add(thread)
        thread = parents[thread]
    return session_fingerprint(thread)


def comparable_path(path):
    value = path.as_posix()
    if os.name == "nt":
        if re.match(r"^//\?/[A-Za-z]:/", value):
            return Path(value[4:])
        if value.lower().startswith("//?/unc/"):
            return Path("//" + value[8:])
    return path


def model_name(value):
    return value if isinstance(value, str) and MODEL.fullmatch(value) else "unknown"


def token_value(value, key):
    if not isinstance(value, dict):
        return None
    tokens = value.get(key)
    return tokens if type(tokens) is int and 0 <= tokens <= 2**53 - 1 else None


def api_nanos(model, usage, total):
    rates = API_RATES.get(model)
    if rates is None:
        return None
    input_tokens, cached, writes, output = (token_value(usage, key) for key in
        ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens"))
    if writes is None and isinstance(usage, dict) and "cache_write_input_tokens" not in usage:
        writes = 0
    if (None in (input_tokens, cached, writes, output) or input_tokens + output != total
            or cached + writes > input_tokens):
        return None
    input_rate, cache_rate, write_rate, output_rate = rates
    input_nanos = (input_tokens - cached - writes) * input_rate + cached * cache_rate + writes * write_rate
    output_nanos = output * output_rate
    result = 2 * input_nanos + 3 * output_nanos // 2 if input_tokens > LONG_CONTEXT else input_nanos + output_nanos
    return result if result <= 2**53 - 1 else None


def timestamp(value):
    if not isinstance(value, str):
        return None
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


class Rollout:
    def __init__(self, saved=None, model=None):
        saved = saved or {}
        self.model = saved.get("model", model_name(model))
        self.tier_settings = saved.get("tier_settings", {})
        self.turn = saved.get("turn")
        self.previous = saved.get("previous")
        self.pending = set(saved.get("pending", []))
        self.expected = set(saved.get("expected", []))
        self.ready = saved.get("ready")
        self.uncertain = saved.get("uncertain", False)

    def state(self):
        return json.dumps({"model": self.model, "tier_settings": self.tier_settings, "turn": self.turn, "previous": self.previous,
                           "pending": sorted(self.pending), "expected": sorted(self.expected),
                           "ready": self.ready, "uncertain": self.uncertain}, separators=(",", ":"))

    def reset(self):
        self.previous = None
        self.pending.clear()
        self.expected.clear()
        self.ready = None
        self.uncertain = False

    def observe(self, record, since):
        kind, payload = record.get("type"), record.get("payload")
        if not isinstance(payload, dict):
            return None
        if kind == "turn_context":
            turn, model = payload.get("turn_id"), model_name(payload.get("model"))
            if turn != self.turn or model != self.model:
                self.reset()
            self.turn, self.model = turn, model
        elif kind == "event_msg":
            event = payload.get("type")
            if event == "thread_settings_applied" and isinstance(payload.get("thread_id"), str):
                settings = payload.get("thread_settings")
                if isinstance(settings, dict):
                    self.tier_settings[payload["thread_id"]] = [settings.get("model"), settings.get("service_tier")]
            if event == "model_reroute":
                model = model_name(payload.get("to_model"))
                if model != "unknown" and model != self.model:
                    self.reset()
                    self.model = model
            elif event in DISCONTINUITIES:
                self.reset()
        elif kind == "response_item":
            if payload.get("type") == "message" and payload.get("role") == "user":
                self.reset()
            else:
                self.tool(payload, record.get("timestamp"))
        elif kind == "token_usage_record":
            return self.receipt(payload, record.get("timestamp"), since)
        return None

    def speed_multiplier(self, payload, model, appeared):
        tier = payload.get("service_tier")
        evidence = 2
        if tier is None:
            thread = payload.get("thread_id")
            settings = self.tier_settings.get(thread) if isinstance(thread, str) else None
            if not settings or settings[0] != model:
                return None
            tier, evidence = settings[1], 1
        if tier in ("default", "standard"):
            return "standard", 1, evidence
        if tier in ("fast", "priority"):
            return "fast", 2, evidence
        if tier == "ultrafast":
            return "ultrafast", (6 if appeared >= ULTRAFAST_LIST_PRICE_START else 3), evidence
        return None

    def tool(self, payload, stamp):
        kind, call_id = payload.get("type"), payload.get("call_id")
        if kind not in CALLS and kind not in OUTPUTS:
            return
        if not isinstance(call_id, str) or not call_id:
            self.uncertain = True
            return
        if kind in CALLS:
            self.pending.add(call_id)
            return
        self.pending.discard(call_id)
        when = timestamp(stamp)
        if call_id in self.expected and when is not None and self.ready is not None:
            self.expected.remove(call_id)
            self.ready = max(self.ready, when)
        elif self.previous is not None:
            self.uncertain = True

    def receipt(self, payload, stamp, since):
        ident = payload.get("response_id")
        appeared = timestamp(stamp)
        tokens = token_value(payload.get("usage"), "total_tokens")
        output = token_value(payload.get("usage"), "output_tokens")
        turn_total = token_value(payload.get("turn_token_usage"), "total_tokens")
        turn = payload.get("turn_id")
        thread = payload.get("thread_id")
        if not isinstance(ident, str) or not ident or appeared is None or tokens is None:
            self.uncertain = True
            return None
        if self.previous and self.previous["id"] == ident:
            return None
        seconds = 0
        if (self.previous and self.ready is not None and self.ready >= since and not self.expected
                and not self.uncertain and turn and turn == self.previous["turn"]
                and thread and thread == self.previous["thread"] and self.model == self.previous["model"]
                and turn_total is not None and self.previous["total"] is not None
                and turn_total - self.previous["total"] == tokens and output
                and appeared > self.ready):
            seconds = appeared - self.ready
        self.previous = {"id": ident, "turn": turn, "thread": thread, "model": self.model, "total": turn_total}
        self.expected, self.pending = self.pending, set()
        self.ready = appeared
        self.uncertain = False
        if appeared < since:
            return None
        key = hashlib.sha256(ident.encode()).hexdigest()
        return since, key, appeared, self.model, tokens, output if seconds else 0, seconds


def rolling_peaks(db, since, now):
    end = int(now) // PEAK_STEP * PEAK_STEP
    span = PEAK_WINDOW_SECONDS // PEAK_STEP
    buckets = dict(db.execute("""SELECT CAST((? - appeared) / ? AS INTEGER) AS bucket,
                                        MAX(output_sample / seconds)
                                 FROM receipts WHERE since=? AND seconds>0 AND appeared>? AND appeared<=?
                                 GROUP BY bucket""", (end, PEAK_STEP, since,
                                                      end - (PEAK_POINTS + span - 1) * PEAK_STEP, end)))
    values = []
    for offset in reversed(range(PEAK_POINTS)):
        peak = max((buckets[i] for i in range(offset, offset + span) if i in buckets), default=None)
        values.append(round(peak, 2) if peak is not None else None)
    return {"end": end, "values": values}


class UsageMeter:
    def __init__(self, home, ledger, since):
        if type(since) is not int or since <= 0:
            raise ValueError("codex_usage_since must be a Unix timestamp")
        self.home = Path(home).resolve()
        self.ledger = Path(ledger)
        self.since = since
        self.scan_since = since
        self.roots = [comparable_path((self.home / name).resolve()) for name in ("sessions", "archived_sessions")]
        self.initialized = False

    def rollouts(self):
        state = (self.home / "state_5.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(state, uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            history = self.home / "thread_history_1.sqlite"
            if history.is_file():
                db.execute("ATTACH DATABASE ? AS history", (history.as_uri() + "?mode=ro",))
                active = """OR threads.id IN (
                    SELECT turn.thread_id FROM history.thread_turns AS turn
                    WHERE turn.status='inProgress' AND NOT EXISTS (
                        SELECT 1 FROM history.thread_turns AS later
                        WHERE later.thread_id=turn.thread_id AND later.rollout_ordinal>turn.rollout_ordinal)
                )"""
            else:
                active = ""
            rows = db.execute(f"""
                SELECT rollout_path, model FROM threads
                WHERE rollout_path IS NOT NULL AND rollout_path<>'' AND (updated_at>=? {active})
            """, (self.scan_since,)).fetchall()
            edges = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_spawn_edges'").fetchone()
            parents = dict(db.execute("SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges")) if edges else {}
            return rows, parents

    def confined_path(self, filename):
        path = Path(filename).resolve()
        if path.suffix == ".jsonl" and any(root in comparable_path(path).parents for root in self.roots):
            return path
        return None

    def read_stream(self, db, path, stream, recorded_model, parents):
        stat = os.fstat(stream.fileno())
        identity = f"{stat.st_dev}:{stat.st_ino}"
        checkpoint = db.execute(
            "SELECT identity,offset,state FROM cursors WHERE since=? AND path=?",
            (self.since, str(path))).fetchone()
        origin, offset, previous = checkpoint or (identity, 0, None)
        if origin != identity or offset > stat.st_size:
            offset, previous = 0, None
        rollout = Rollout(json.loads(previous) if previous else None, recorded_model)
        stream.seek(offset)
        while line := stream.readline():
            if not line.endswith(b"\n"):
                break
            offset = stream.tell()
            head = line[:256]
            if not any(marker in head for marker in MARKERS):
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                rollout.uncertain = True
                continue
            receipt = rollout.observe(record, self.since) if isinstance(record, dict) else None
            if receipt:
                inserted = db.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?,?,?,?,?)", receipt)
                period, fingerprint, appeared, model, tokens, _, _ = receipt
                nanos = api_nanos(model, record["payload"].get("usage"), tokens)
                if nanos is not None:
                    db.execute("INSERT OR IGNORE INTO api_receipts VALUES (?,?,?,?)",
                               (period, fingerprint, tokens, nanos))
                speed = rollout.speed_multiplier(record["payload"], model, appeared)
                if speed is not None:
                    tier, multiplier, evidence = speed
                    db.execute("""INSERT INTO api_speed_receipts(since,fingerprint,model,tier,extra,evidence)
                        SELECT r.since,r.fingerprint,r.model,?,COALESCE(a.nanos,0)*(?-1),? FROM receipts r
                        LEFT JOIN api_receipts a USING(since,fingerprint)
                        WHERE r.since=? AND r.fingerprint=? AND r.model=? AND r.tokens=?
                        ON CONFLICT(since,fingerprint) DO UPDATE SET tier=excluded.tier,extra=excluded.extra,
                            evidence=excluded.evidence WHERE excluded.evidence>api_speed_receipts.evidence""",
                               (tier, multiplier, evidence, period, fingerprint, model, tokens))
                if inserted.rowcount:
                    session = root_session(record["payload"].get("thread_id"), parents)
                    if session:
                        db.execute("INSERT OR IGNORE INTO task_receipt_outbox VALUES (?,?,?,?)",
                                   (fingerprint, session, appeared, tokens))
        updated = (identity, offset, rollout.state())
        if updated != checkpoint:
            db.execute("""INSERT OR REPLACE INTO cursors
                          (since,path,identity,offset,state) VALUES (?,?,?,?,?)""",
                       (self.since, str(path), *updated))

    def refresh(self, now=None):
        now = time.time() if now is None else now
        rows, parents = self.rollouts()
        with closing(sqlite3.connect(self.ledger, timeout=2)) as db, db:
            if not self.initialized:
                db.executescript(SCHEMA)
                base_replay = db.execute("INSERT OR IGNORE INTO api_replays VALUES (?)", (self.since,)).rowcount
                speed_replay = db.execute("INSERT OR IGNORE INTO api_speed_replays VALUES (?)", (self.since,)).rowcount
                if base_replay or speed_replay:
                    db.execute("UPDATE cursors SET offset=0,state='{}' WHERE since=?", (self.since,))
            for filename, model in rows:
                try:
                    path = self.confined_path(filename)
                    if path:
                        with path.open("rb") as stream:
                            self.read_stream(db, path, stream, model, parents)
                except FileNotFoundError:
                    continue
            calls, tokens, output, seconds = db.execute(
                """SELECT COALESCE(SUM(calls),0),COALESCE(SUM(tokens),0),
                          COALESCE(SUM(output_sample),0),COALESCE(SUM(seconds),0)
                   FROM model_totals WHERE since=?""",
                (self.since,)).fetchone()
            models = db.execute("""SELECT model,calls FROM model_totals WHERE since=? AND model<>'unknown'
                                 ORDER BY calls DESC,tokens DESC,model LIMIT ?""",
                                (self.since, MODEL_SAMPLE_LIMIT)).fetchall()
            priced = db.execute("""SELECT tokens,nanos,COALESCE(extra,0) FROM api_totals
                                   LEFT JOIN api_speed_totals USING(since) WHERE since=?""", (self.since,)).fetchone()
            speeds = {}
            for model, tier, count in db.execute("SELECT model,tier,calls FROM model_speed_totals WHERE since=? AND calls>0",
                                                  (self.since,)):
                speeds.setdefault(model, {})[tier] = count
            history = rolling_peaks(db, self.since, now)
            peak = db.execute("""SELECT output_sample / seconds AS tps, appeared FROM receipts
                                 WHERE since=? AND seconds>0 AND appeared>? AND appeared<=?
                                 ORDER BY tps DESC, appeared DESC LIMIT 1""",
                              (self.since, now - PEAK_WINDOW_SECONDS, now)).fetchone()
        self.initialized = True
        self.scan_since = max(self.since, int(now) - 60)
        result = {"since": self.since, "tokens": tokens, "calls": calls,
                "top_model": models[0][0] if models else None, "tps": round(output / seconds, 2) if seconds else None,
                "models": [{"model": model, "calls": count, **({"speeds": speeds[model]} if model in speeds else {})}
                           for model, count in models]}
        if priced:
            result.update(api_priced_tokens=priced[0], api_value_nanos=priced[1]+priced[2], api_speed_nanos=priced[2])
        if peak:
            result["recent_peak"] = {"tps": round(peak[0], 2), "at": peak[1]}
        result["peak_history"] = history
        return result

    def pending_task_receipts(self):
        with closing(sqlite3.connect(self.ledger, timeout=2)) as db:
            return db.execute("SELECT fingerprint,session,appeared,tokens FROM task_receipt_outbox "
                              "ORDER BY appeared LIMIT ?", (RECEIPT_BATCH,)).fetchall()

    def acknowledge_task_receipts(self, receipts):
        with closing(sqlite3.connect(self.ledger, timeout=2)) as db, db:
            db.executemany("DELETE FROM task_receipt_outbox WHERE fingerprint=?", ((row[0],) for row in receipts))
