"""Token Counter(Codex): stdout is reserved for MCP messages."""
import argparse
import base64
import collections
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from fcntl import LOCK_EX, flock
from pathlib import Path

HERE = Path(__file__).resolve().parent
UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])", re.I)
KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
ZERO = dict.fromkeys(KEYS, 0)
UI = "ui://token-counter-codex/panel.html"
OVERVIEW = "ui://token-counter-codex/overview.html"
THEME_EDITOR = "ui://token-counter-codex/theme.html"
VERSION = "0.1.23"
ACTIVITY_WEEKS = 52
PREFERENCES = "token-counter-settings.json"
THEME_PREFERENCES = "token-counter-theme.json"
LOCALES = json.loads((HERE / "locales.json").read_text(encoding="utf-8"))
THEMES = json.loads((HERE / "themes.json").read_text(encoding="utf-8"))
THEME_PRESETS = (*THEMES["presets"], "custom")
COLOR_KEYS = {key for group in THEMES["groups"].values() for key in group}
COLOR_VALUE = re.compile(r"#[0-9a-fA-F]{6}")
LANGUAGE_NAMES = dict(LOCALES["languages"])
LANGUAGE_CODES = {name: code for code, name in LOCALES["languages"]}
LANGUAGE_INDEX = {code: index for index, code in enumerate(LANGUAGE_NAMES)}
DEFAULT_LANGUAGE = "zh-CN"
LANGUAGE_SCHEMA = {"type": "string", "enum": list(LANGUAGE_CODES)}
SETTINGS = {"openai/settings": {"readTool": "settings.read", "updateTool": "settings.update"}}
PANEL_PAYLOAD = json.dumps({**LOCALES, "themes": THEMES}, ensure_ascii=False).replace("<", "\\u003c")
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
LOCAL_UPDATE = {**READ_ONLY, "readOnlyHint": False, "idempotentHint": True}
NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
APP_ONLY = {"ui": {"visibility": ["app"]}}
ICONS = [{"src": "data:image/png;base64," + base64.b64encode((HERE / "assets/usage-icon.png").read_bytes()).decode("ascii"),
          "mimeType": "image/png", "sizes": ["64x64"]}]
STARTS = {"task_started", "turn_started"}
ENDS = {"task_complete", "task_completed", "turn_complete", "turn_completed", "turn_aborted"}
USAGE_RECORDS = r'"(?:session_meta|token_count|turn_context|' + "|".join(sorted(STARTS | ENDS)) + r')"'
ACTIVITY_EVENTS = re.compile(USAGE_RECORDS.encode("ascii"))
CACHE = collections.OrderedDict()
SUMMARY_CACHE = {}
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,95}")


def usage(raw):
    if not isinstance(raw, dict):
        return None
    if any(type(raw.get(k)) is not int or raw[k] < 0 for k in ("input_tokens", "output_tokens")):
        return None
    answer = {k: raw.get(k) if type(raw.get(k)) is int and raw[k] >= 0 else None for k in KEYS}
    if answer["total_tokens"] is None:
        answer["total_tokens"] = answer["input_tokens"] + answer["output_tokens"]
    return answer


def delta(high, low):
    if high is None or low is None or any(high[k] is not None and low[k] is not None and high[k] < low[k] for k in KEYS):
        return None
    return {k: high[k] - low[k] if high[k] is not None and low[k] is not None else None for k in KEYS}


def token_snapshot(obj):
    if not isinstance(obj, dict) or obj.get("type") != "event_msg":
        return None
    event = obj.get("payload")
    if not isinstance(event, dict) or event.get("type") != "token_count":
        return None
    info = event.get("info")
    return usage(info.get("total_token_usage")) if isinstance(info, dict) else None


def model_context(data, contexts):
    turn_id, model = data.get("turn_id"), data.get("model")
    if isinstance(turn_id, str) and isinstance(model, str) and MODEL.fullmatch(model):
        contexts[turn_id].add(model)


def usage_record(line):
    if not line.endswith(b"\n") or not ACTIVITY_EVENTS.search(line):
        return None
    try:
        obj = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    return obj if isinstance(obj, dict) else None


class ThreadUsage:
    def __init__(self):
        self.total = self.committed_total = self.active = None
        self.unassigned = self.saw_meta = False
        self.history = []
        self.contexts = collections.defaultdict(set)
        self.results = {}

    def snapshot(self, status, when=None):
        turn = self.active
        return {"number": len(self.history) + 1, "time": when or turn["start"], "status": status,
                "models": sorted(self.contexts.get(turn["turn_id"], ())) if turn["turn_id"] else [],
                "usage": delta(turn["last"], turn["base"]) if not turn["uncertain"] else None}

    def finish(self, status, when=None):
        self.history.append(self.snapshot(status, when))
        self.committed_total = self.total
        self.active = None
        self.results.clear()

    def add(self, obj):
        record_type = obj.get("type")
        if record_type == "session_meta":
            self.saw_meta = True
        data = obj.get("payload")
        if not isinstance(data, dict):
            return
        if record_type == "turn_context":
            model_context(data, self.contexts)
            self.results.pop(False, None)
        if record_type != "event_msg":
            return
        kind = data.get("type")
        if not isinstance(kind, str):
            return
        turn_id = data.get("turn_id") if isinstance(data.get("turn_id"), str) else None
        if kind in STARTS:
            if self.active is not None:
                if turn_id and turn_id == self.active["turn_id"]:
                    return
                self.finish("interrupted")
            self.results.pop(False, None)
            self.active = {"turn_id": turn_id, "base": self.total if self.total is not None else (ZERO if self.saw_meta else None),
                           "last": None, "start": obj.get("timestamp"), "uncertain": False}
        elif kind == "token_count":
            snap = token_snapshot(obj)
            if snap is None:
                return
            if self.active is None:
                self.unassigned |= snap != self.total
                self.committed_total = snap
                self.results.clear()
            elif not turn_id or not self.active["turn_id"] or self.active["turn_id"] == turn_id:
                self.active["last"] = snap
            elif snap != self.total:
                self.active["uncertain"] = True
            self.total = snap
            self.results.pop(False, None)
        elif kind in ENDS and self.active is not None:
            if turn_id and self.active["turn_id"] and turn_id != self.active["turn_id"]:
                return
            self.finish("interrupted" if kind == "turn_aborted" else "recorded", obj.get("timestamp"))

    def result(self, settled=False):
        if settled in self.results:
            return self.results[settled]
        total = self.committed_total if settled else self.total
        unfinished = self.snapshot("in_progress") if self.active is not None and not settled else None
        model_usage = collections.Counter()
        for item in self.history + ([unfinished] if unfinished else []):
            if item["usage"] is not None and len(item["models"]) == 1:
                model_usage[item["models"][0]] += item["usage"]["total_tokens"]
        breakdown = []
        if total is not None and sum(model_usage.values()) <= total["total_tokens"]:
            breakdown = [{"model": name, "tokens": count} for name, count in model_usage.most_common() if count]
            unknown = total["total_tokens"] - sum(model_usage.values())
            if unknown:
                breakdown.append({"model": None, "tokens": unknown})
        result = {"total": total, "turn": unfinished or (self.history[-1] if self.history else None),
                  "history": self.history.copy(), "model_usage": breakdown, "unassigned": self.unassigned}
        self.results[settled] = result
        return result


def parse(lines):
    stats = ThreadUsage()
    for line in lines:
        obj = usage_record(line.encode("utf-8") if isinstance(line, str) else line)
        if obj is not None:
            stats.add(obj)
    return stats.result()


class RolloutReader:
    """Keep the parser and byte position of the last complete JSONL record."""
    def __init__(self, parser):
        self.parser = parser
        self.offset = 0
        self.stamp = None
        self.prefix = self.tail = b""

    def read(self, stream, stamp):
        if stamp == self.stamp:
            return
        size = stamp[-1]
        if self.stamp is not None:
            if stamp[:2] != self.stamp[:2] or size <= self.stamp[-1] or not self.prefix_matches(stream):
                self.__init__(type(self.parser)())
        stream.seek(self.offset)
        while self.offset < size:
            line = stream.readline(size - self.offset)
            if not line.endswith(b"\n"):
                break
            self.offset += len(line)
            obj = usage_record(line)
            if obj is not None:
                self.parser.add(obj)
        stream.seek(0)
        self.prefix = stream.read(min(self.offset, 256))
        stream.seek(max(0, self.offset - 256))
        self.tail = stream.read(min(self.offset, 256))
        self.stamp = stamp

    def prefix_matches(self, stream):
        stream.seek(0)
        if stream.read(len(self.prefix)) != self.prefix:
            return False
        stream.seek(self.offset - len(self.tail))
        return stream.read(len(self.tail)) == self.tail


def read_rollout(path, cache, parser_type):
    with path.open("rb") as stream:
        st = os.fstat(stream.fileno())
        stamp = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        reader = cache.get(path)
        if reader is None:
            reader = cache[path] = RolloutReader(parser_type())
        reader.read(stream, stamp)
        return reader.parser


def sessions(home):
    for root, status in (("sessions", "Active"), ("archived_sessions", "Archived")):
        base = home / root
        if base.is_symlink():
            continue
        for path in base.rglob("rollout-*.jsonl"):
            match = UUID.search(path.stem)
            if not match or path.is_symlink():
                continue
            try:
                if not path.is_file() or base.resolve() not in path.resolve().parents:
                    continue
                mtime = path.stat().st_mtime
                yield (match.group().lower(), path, status, mtime)
            except OSError:
                continue


def catalog(home, ident=None):
    entries = {}
    for sid, path, status, mtime in sessions(home):
        if ident and ident != sid:
            continue
        same = entries.get(sid)
        if same is None or (mtime, status == "Active") > (same[-1], same[-2] == "Active"):
            entries[sid] = (sid, path, status, mtime)
    return sorted(entries.values(), key=lambda x: (-x[-1], x[0]))


def get_stats(home, thread, locale=DEFAULT_LANGUAGE, settled=False):
    raw = str(thread or "").strip()
    if not raw:
        return {"sessions": [{"id": x[0], "status": x[2], "modified": datetime.fromtimestamp(x[3],timezone.utc).isoformat()}
                             for x in catalog(home)[:30]]}
    m = UUID.search(raw) if len(raw) < 2048 else None
    if not m:
        return {"error": message("invalid_link", locale)}
    records = catalog(home, m.group().lower())
    if not records:
        return {"error": message("missing_log", locale)}
    sid, path, status, _ = records[0]
    try:
        stats = read_rollout(path, CACHE, ThreadUsage)
        CACHE.move_to_end(path)
        if len(CACHE) > 16:
            CACHE.popitem(last=False)
        return {"id": sid, "status": status, **stats.result(settled and status != "Archived")}
    except OSError:
        return {"error": message("read_log_failed", locale)}

def is_subagent(source):
    if isinstance(source, dict):
        return "subagent" in source
    if isinstance(source, str):
        return source.lower() == "subagent" or bool(re.match(r'\s*\{\s*"subagent"\s*:', source))
    return False


def read_thread_index(home):
    candidates = (p for p in home.glob("state_*.sqlite") if re.fullmatch(r"state_\d+", p.stem) and not p.is_symlink())
    path = max(candidates, key=lambda p: int(p.stem.split("_")[-1]), default=None)
    if path is None:
        return {}
    try:
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.4)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            names = "COALESCE(NULLIF(name, ''), title)" if "name" in columns else "title"
            rows = db.execute(f"SELECT id, {names}, archived, updated_at, source, tokens_used FROM threads")
            return {sid.lower(): (title, bool(archived), updated, source, tokens)
                    for sid, title, archived, updated, source, tokens in rows if isinstance(sid, str) and UUID.fullmatch(sid)}
    except sqlite3.Error:
        return {}


def record_datetime(obj):
    value = obj.get("timestamp")
    if isinstance(value, str):
        try:
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if when.tzinfo is not None:
                return when.astimezone(timezone.utc)
        except (ValueError, OverflowError, OSError):
            pass
    return None


class ActivityUsage:
    def __init__(self):
        self.subagent = False
        self.total = self.committed_total = self.baseline = self.active = None
        self.contexts = collections.defaultdict(set)
        self.committed_at = self.latest_at = None
        self.activity = collections.Counter()
        self.pending = collections.Counter()
        self.results = {}

    def finish(self, when):
        self.activity.update(self.pending)
        self.pending.clear()
        self.committed_total = self.total
        self.committed_at = when or self.latest_at or self.committed_at
        self.active = None

    def add(self, obj):
        if self.subagent:
            return
        data = obj.get("payload")
        if not isinstance(data, dict):
            return
        record_type, kind = obj.get("type"), data.get("type")
        if record_type == "session_meta":
            self.subagent = is_subagent(data.get("source"))
            if self.baseline is None:
                self.baseline = 0
            self.results.clear()
            return
        if record_type == "turn_context":
            model_context(data, self.contexts)
            self.results.clear()
            return
        if record_type != "event_msg" or not isinstance(kind, str):
            return
        turn_id = data.get("turn_id") if isinstance(data.get("turn_id"), str) else None
        if kind in STARTS:
            if self.active is not None:
                if turn_id and self.active[0] == turn_id:
                    return
                self.finish(None)
                self.results.clear()
            self.active = (turn_id,)
        elif kind in ENDS and self.active is not None:
            if not turn_id or not self.active[0] or turn_id == self.active[0]:
                self.finish(record_datetime(obj))
                self.results.clear()
        elif kind == "token_count":
            snap = token_snapshot(obj)
            if snap is None or snap == self.total:
                return
            self.total = snap
            tokens = snap["total_tokens"]
            when = record_datetime(obj)
            if when is not None:
                self.latest_at = when
            day = when.date() if when is not None else None
            if day is not None and self.baseline is not None and tokens > self.baseline:
                active_id = self.active[0] if self.active is not None else None
                activity = self.pending if self.active is not None else self.activity
                activity[day, turn_id or active_id] += tokens - self.baseline
            self.baseline = tokens if self.baseline is None else max(tokens, self.baseline)
            if self.active is None:
                self.committed_total = snap
                self.committed_at = when or self.committed_at
                self.results.clear()
            else:
                self.results.pop(False, None)

    def result(self, first_day, settled):
        cached = self.results.get(settled)
        if cached is not None and cached[0] == first_day:
            return cached[1]
        daily = collections.defaultdict(collections.Counter)
        for activity in (self.activity,) if settled else (self.activity, self.pending):
            for (day, turn_id), count in activity.items():
                if day >= first_day:
                    names = self.contexts.get(turn_id, ())
                    daily[day][next(iter(names)) if len(names) == 1 else None] += count
        total = self.committed_total if settled else self.total
        result = self.subagent, total, daily
        self.results[settled] = first_day, result
        return result


def rollout_summary(path, first_day, settled=False):
    stats = read_rollout(path, SUMMARY_CACHE, ActivityUsage)
    subagent, total, activity = stats.result(first_day, settled)
    return subagent, total, activity, stats


def get_overview(home, today=None, settled=False):
    today = today or datetime.now(timezone.utc).date()
    week_start = today - timedelta(days=(today.weekday() + 1) % 7)
    first_day = week_start - timedelta(weeks=ACTIVITY_WEEKS - 1)
    daily = collections.defaultdict(collections.Counter)
    index = read_thread_index(home)
    logs = {sid: (path, status, updated) for sid, path, status, updated in catalog(home)}
    for path in SUMMARY_CACHE.keys() - {item[0] for item in logs.values()}:
        del SUMMARY_CACHE[path]
    groups = {"active": [], "archived": []}
    for sid in index.keys() | logs.keys():
        title, archived, updated, source, indexed_tokens = index.get(sid, (None, None, None, None, None))
        if is_subagent(source):
            continue
        total = None
        active_turn = False
        if sid in logs:
            path, status, modified = logs[sid]
            if archived is None:
                archived = status == "Archived"
            require_settled = settled and not archived
            try:
                subagent, total, activity, stats = rollout_summary(path, first_day, require_settled)
                if subagent:
                    continue
                active_turn = require_settled and stats.active is not None
                if require_settled and stats.committed_at is not None:
                    updated = stats.committed_at.timestamp()
                elif active_turn:
                    updated = None
                for day, breakdown in activity.items():
                    daily[day].update(breakdown)
            except OSError:
                pass
            if not updated and not active_turn:
                updated = modified
        tokens = total["total_tokens"] if total is not None else indexed_tokens
        if total is None and active_turn:
            tokens = None
        if total is None and (type(tokens) is not int or tokens <= 0):
            tokens = None
        timestamp = datetime.fromtimestamp(updated, timezone.utc).isoformat() if updated else None
        groups["archived" if archived else "active"].append({
            "id": sid, "title": title.strip()[:180] if isinstance(title, str) else "",
            "updated": timestamp, "tokens": tokens, "usage": total,
        })

    def group_summary(rows):
        rows.sort(key=lambda row: (-(row["tokens"] if row["tokens"] is not None else -1), row["title"], row["id"]))
        known = [row["tokens"] for row in rows if row["tokens"] is not None]
        return {"tokens": sum(known) if known or not rows else None, "missing": len(rows) - len(known), "sessions": rows}

    active, archived = (group_summary(groups[key]) for key in ("active", "archived"))
    known = [group["tokens"] for group in (active, archived) if group["tokens"] is not None and group["sessions"]]
    days = [first_day + timedelta(days=offset) for offset in range((today - first_day).days + 1)]
    return {"active": active, "archived": archived,
            "activity": [{"date": day.isoformat(), "tokens": sum(daily[day].values()),
                          "models": [{"model": model, "tokens": tokens} for model, tokens in daily[day].most_common()]}
                         for day in days],
            "tokens": sum(known) if known else (None if groups["active"] or groups["archived"] else 0)}


def panel_stats(home, args, thread_id=None):
    locale = load_locale(home)
    settled = args.get("settled") is True
    mode = args.get("mode")
    if mode == "overview":
        data = get_overview(home, settled=settled)
    elif mode == "theme":
        data = {}
    elif mode == "current":
        data = get_stats(home, thread_id, locale, settled) if isinstance(thread_id, str) and UUID.fullmatch(thread_id) else {}
        if "id" not in data:
            data = {"unavailable": True}
    else:
        data = get_stats(home, args.get("thread"), locale, settled)
    data = {**data, "locale": locale, "theme": load_theme(home)}
    if settled:
        revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        if revision == args.get("revision"):
            return {"unchanged": True}
        data["revision"] = revision
    return data


def text_result(message, data=None):
    result = {"content": [{"type": "text", "text": message}]}
    if data is not None:
        result["_meta"] = {"tokenCounter": data}
    return result


def message(key, locale):
    return LOCALES["messages"][key][LANGUAGE_INDEX[locale]]


def read_preferences(home, file):
    try:
        stored = json.loads((home / file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def load_locale(home):
    code = read_preferences(home, PREFERENCES).get("locale")
    return code if isinstance(code, str) and code in LANGUAGE_NAMES else DEFAULT_LANGUAGE


def write_preferences(home, file, data):
    # The settings tool may run in a different process from an open panel.
    with tempfile.TemporaryDirectory(prefix=".token-counter-", dir=home) as tmp:
        pending = Path(tmp) / file
        pending.write_text(json.dumps(data) + "\n", encoding="utf-8")
        pending.replace(home / file)


def save_locale(home, code):
    write_preferences(home, PREFERENCES, {"locale": code})


def rgb_colors(source):
    if not isinstance(source, dict):
        return {}
    return {key: color.lower() for key, color in source.items()
            if key in COLOR_KEYS and isinstance(color, str) and COLOR_VALUE.fullmatch(color)}


def load_theme(home):
    state = read_preferences(home, THEME_PREFERENCES)
    preset, base = state.get("preset"), state.get("base")
    return {"preset": preset if preset in THEME_PRESETS else "current",
            "base": base if isinstance(base, str) and base in THEMES["presets"] else "current",
            "colors": rgb_colors(state.get("colors")), "frosted": state.get("frosted") is True}


def save_theme(home, changes):
    # Native settings and a color editor can save at the same time.
    with (home / ".token-counter-theme.lock").open("a", encoding="utf-8") as lock:
        flock(lock, LOCK_EX)
        theme = {**load_theme(home), **changes}
        write_preferences(home, THEME_PREFERENCES, theme)
        return theme


def native_settings(home, show_schema=False):
    locale, theme = load_locale(home), load_theme(home)
    result = {"values": {"language": LANGUAGE_NAMES[locale], "preset": message(f"theme_{theme['preset']}", locale),
                         "frosted": theme["frosted"]}}
    if show_schema:
        result["schema"] = {"type": "object", "properties": {
            "language": {**LANGUAGE_SCHEMA, "title": message("language", locale)},
            "preset": {"type": "string", "title": message("theme_preset", locale),
                       "enum": [message(f"theme_{preset}", locale) for preset in THEME_PRESETS]},
            "frosted": {"type": "boolean", "title": message("theme_frosted", locale)},
        }}
        result["layout"] = [{"kind": "group", "title": message("appearance", locale), "items": [
            {"kind": "property", "property": "language"}, {"kind": "property", "property": "preset"},
            {"kind": "property", "property": "frosted"}, {"kind": "tool", "tool": "open_token_theme"},
        ]}]
    return {"content": [], "structuredContent": result}


def update_native_settings(home, fields):
    if not isinstance(fields, dict) or not fields or fields.keys() - {"language", "preset", "frosted"}:
        raise ValueError("Unsupported appearance setting")
    locale = load_locale(home)
    changes = {}
    if "frosted" in fields:
        if type(fields["frosted"]) is not bool:
            raise ValueError("Invalid frosted-card value")
        changes["frosted"] = fields["frosted"]
    if "preset" in fields:
        names = {message(f"theme_{preset}", locale): preset for preset in THEME_PRESETS}
        selected = fields["preset"]
        if not isinstance(selected, str) or selected not in names:
            raise ValueError("Unsupported theme preset")
        changes["preset"] = names[selected]
    if "language" in fields:
        selected = fields["language"]
        if not isinstance(selected, str) or selected not in LANGUAGE_CODES:
            raise ValueError("Unsupported interface language")
        save_locale(home, LANGUAGE_CODES[selected])
    if changes:
        save_theme(home, changes)
    return native_settings(home)


TOOLS = [
    {"name": "open_token_counter", "title": "Token Counter(Codex)",
     "description": "Open the read-only Codex token counter.",
     "inputSchema": NO_ARGS, "annotations": READ_ONLY, "icons": ICONS,
     "_meta": {"ui": {"resourceUri": UI}, "openai/ui": {"entrypoints": [{"type": "thread"}]}}},
    {"name": "open_token_overview", "title": "Token Counter 总览",
     "description": "Open local Codex token totals for all conversations.",
     "inputSchema": NO_ARGS, "annotations": READ_ONLY, "icons": ICONS,
     "_meta": {"ui": {"resourceUri": OVERVIEW}, "openai/ui": {"entrypoints": [{"type": "global"}]}}},
    {"name": "open_token_theme", "title": "自定义颜色", "description": "Open the local RGB theme editor.",
     "inputSchema": NO_ARGS, "annotations": READ_ONLY, "icons": ICONS,
     "_meta": {"ui": {"resourceUri": THEME_EDITOR, "visibility": ["app"]}}},
    {"name": "read_token_counter", "title": "Read local Codex token statistics",
     "description": "Read only locally logged token counts, never transcript text.",
     "inputSchema": {"type": "object", "properties": {"thread": {"type": "string", "maxLength": 2048},
                                                       "mode": {"enum": ["current", "overview", "theme"]},
                                                       "settled": {"type": "boolean"},
                                                       "revision": {"type": "string", "maxLength": 64}},
                     "additionalProperties": False},
     "annotations": READ_ONLY, "_meta": APP_ONLY},
    {"name": "settings.read", "description": "Read local appearance and interface language preferences.",
     "inputSchema": NO_ARGS, "annotations": READ_ONLY, "_meta": APP_ONLY,
     "outputSchema": {"type": "object", "required": ["schema", "values"], "properties": {
         "schema": {"type": "object"}, "values": {"type": "object"}, "layout": {"type": "array", "items": {"type": "object"}},
     }}},
    {"name": "settings.update", "description": "Save local appearance and interface language preferences.",
     "inputSchema": {"type": "object", "required": ["set"], "additionalProperties": False, "properties": {
         "set": {"type": "object", "minProperties": 1, "additionalProperties": False,
                 "properties": {"language": LANGUAGE_SCHEMA, "preset": {"type": "string"}, "frosted": {"type": "boolean"}}},
     }},
     "annotations": LOCAL_UPDATE,
     "_meta": APP_ONLY, "outputSchema": {"type": "object", "required": ["values"], "properties": {"values": {"type": "object"}}}},
    {"name": "set_token_theme", "description": "Save the selected RGB colors and card material for Token Counter.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["preset", "base", "colors", "frosted"],
                     "properties": {"preset": {"enum": list(THEME_PRESETS)}, "base": {"enum": list(THEMES["presets"])},
                                    "colors": {"type": "object", "additionalProperties": False,
                                               "properties": {key: {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"} for key in sorted(COLOR_KEYS)}},
                                    "frosted": {"type": "boolean"}}},
     "annotations": LOCAL_UPDATE, "_meta": APP_ONLY},
]


def panel_markup(locale=DEFAULT_LANGUAGE, view="thread", local=False, theme=None):
    html = (HERE / "panel.html").read_text(encoding="utf-8")
    html = html.replace('data-locale="zh-CN"', f'data-locale="{locale}"', 1)
    html = html.replace('<script type="application/json" id="locale-pack">{}</script>',
                        f'<script type="application/json" id="locale-pack">{PANEL_PAYLOAD}</script>', 1)
    html = html.replace('data-view="thread"', f'data-view="{view}"', 1)
    if theme is not None:
        initial_theme = json.dumps(theme).replace("<", "\\u003c")
        html = html.replace('<script type="application/json" id="initial-theme">{}</script>',
                            f'<script type="application/json" id="initial-theme">{initial_theme}</script>', 1)
    if local:
        html = html.replace('data-transport="mcp"', 'data-transport="local"', 1)
    return html


def dispatch(method, p, home):
    if method in ("initialize", "server/discover"):
        v = p.get("protocolVersion")
        if v not in {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28"}:
            v = "2025-11-25"
        return {"protocolVersion": v, "capabilities": {"tools": {}, "resources": {}, "extensions": SETTINGS,
                                                       "experimental": SETTINGS},
                "serverInfo": {"name": "token-counter-codex", "title": "Token Counter(Codex)",
                               "version": VERSION, "icons": ICONS}}
    if method in ("ping", "logging/setLevel"):
        return {}
    if method == "tools/list":
        locale = load_locale(home)
        titles = {"open_token_overview": f"Token Counter · {message('overview', locale)}",
                  "open_token_theme": message("theme_editor", locale)}
        return {"tools": [{**tool, "title": titles[tool["name"]]} if tool["name"] in titles else tool for tool in TOOLS]}
    if method == "resources/list":
        return {"resources": [{"uri": uri, "name": name, "mimeType": "text/html;profile=mcp-app"}
                              for uri, name in ((UI, "Token Counter(Codex)"), (OVERVIEW, "Token Counter 总览"), (THEME_EDITOR, "Token Counter Theme"))]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    views = {UI: "thread", OVERVIEW: "overview", THEME_EDITOR: "theme"}
    if method == "resources/read" and p.get("uri") in views:
        return {"contents": [{"uri": p["uri"], "mimeType": "text/html;profile=mcp-app",
                              "text": panel_markup(load_locale(home), views[p["uri"]], theme=load_theme(home)),
                              "_meta": {"ui": {"prefersBorder": False, "csp": {}}}}]}
    if method == "tools/call":
        name = p.get("name")
        if name in ("open_token_counter", "open_token_overview", "open_token_theme"):
            return text_result("Token Counter(Codex) ready.")
        if name == "settings.read":
            return native_settings(home, show_schema=True)
        if name == "settings.update":
            return update_native_settings(home, (p.get("arguments") or {}).get("set"))
        if name == "set_token_theme":
            args = p.get("arguments") or {}
            preset, base, colors, frosted = (args.get(key) for key in ("preset", "base", "colors", "frosted"))
            checked = rgb_colors(colors)
            if (preset not in THEME_PRESETS or not isinstance(base, str) or base not in THEMES["presets"]
                    or not isinstance(colors, dict) or checked.keys() != colors.keys() or type(frosted) is not bool):
                raise ValueError("Invalid theme colors or material")
            changes = {"preset": preset, "frosted": frosted}
            if preset == "custom":
                changes.update(base=base, colors=checked)
            return text_result("Theme saved.", {"theme": save_theme(home, changes)})
        if name == "read_token_counter":
            data = panel_stats(home, p.get("arguments") or {}, (p.get("_meta") or {}).get("threadId"))
            return text_result("Local data is displayed in the panel.", data)
    raise KeyError(method)


def serve_stdio(home):
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or "id" not in message:
                continue
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            try:
                reply["result"] = dispatch(message.get("method"), message.get("params") or {}, home)
            except KeyError:
                reply["error"] = {"code": -32601, "message": "Method or resource not found"}
            except (TypeError, ValueError, AttributeError):
                reply["error"] = {"code": -32602, "message": "Invalid parameters"}
            except OSError:
                reply["error"] = {"code": -32603, "message": "A local file was unavailable"}
            print(json.dumps(reply, ensure_ascii=True), flush=True)
        except (ValueError, TypeError):
            continue


def serve_web(home):
    # Optional standalone preview. No CORS, external requests, writes, or non-loopback binding.
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlsplit

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            route = urlsplit(self.path)
            if route.path in ("/", "/overview", "/theme"):
                data = panel_markup(load_locale(home), route.path.lstrip("/") or "thread",
                                    local=True, theme=load_theme(home)).encode()
                mime = "text/html; charset=utf-8"
            elif route.path == "/stats" and self.headers.get("X-Token-Counter") == "local":
                query = parse_qs(route.query)
                args = {key: values[0] for key, values in query.items()}
                args["settled"] = args.get("settled") == "true"
                data = json.dumps(panel_stats(home, args)).encode()
                mime = "application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        print(f"Open http://127.0.0.1:{server.server_port}/  (Ctrl+C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--web", action="store_true", help="Optional offline browser preview")
    parser.add_argument("--codex-home", type=Path, default=Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"))
    opts = parser.parse_args()
    (serve_web if opts.web else serve_stdio)(opts.codex_home.expanduser())
