import base64
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, timedelta
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import server

SID = "019adf10-bc33-7087-ab08-c1e8aa7fc010"


def rec(kind, **data):
    return json.dumps({"type": "event_msg", "payload": {"type": kind, **data}}) + "\n"


def snap(i,o,c=0,r=0):
    return rec("token_count",info={"total_token_usage": dict(zip(server.KEYS,(i,c,o,r,i+o))),
                                  "last_token_usage":{"input_tokens":1,"output_tokens":1}})


META = '{"type":"session_meta","payload":{}}\n'
START = rec("task_started",turn_id="a")
END = rec("task_complete",turn_id="a")
FIXTURE = [META, START, snap(200,20,50,7), snap(800,40,500,13), snap(800,40,500,13), END,
           START, snap(1400,90,1000,37), END]


class CounterTest(unittest.TestCase):
    def test_readers_only_parse_new_complete_records_and_handle_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.jsonl"
            byte_prefix = "".join(FIXTURE).encode()
            large_record = rec("agent_message", message="界" * 150000).encode()
            new_snapshot = snap(1500, 120, 1100, 45).encode()
            path.write_bytes(byte_prefix + large_record)
            for parser_type in (server.ThreadUsage, server.ActivityUsage):
                with self.subTest(parser=parser_type.__name__):
                    cache = {}
                    path.write_bytes(byte_prefix + large_record)
                    reader = server.read_rollout(path, cache, parser_type)
                    self.assertEqual(reader.total["total_tokens"], 1490)
                    with path.open("ab") as stream:
                        stream.write(START.encode() + new_snapshot[:-2])
                    server.read_rollout(path, cache, parser_type)
                    self.assertEqual(reader.total["total_tokens"], 1490)
                    with path.open("ab") as stream:
                        stream.write(new_snapshot[-2:] + END.encode())
                    with patch.object(server, "usage_record", wraps=server.usage_record) as decode:
                        self.assertIs(server.read_rollout(path, cache, parser_type), reader)
                        self.assertEqual([call.args[0] for call in decode.call_args_list],
                                         [new_snapshot, END.encode()])
                        self.assertEqual(reader.total["total_tokens"], 1620)
                        decode.reset_mock()
                        server.read_rollout(path, cache, parser_type)
                        decode.assert_not_called()
                    path.write_bytes(b"{}\n" + snap(8, 1).encode())
                    clean = server.read_rollout(path, cache, parser_type)
                    self.assertIsNot(clean, reader)
                    self.assertEqual(clean.total["total_tokens"], 9)
                    replacement = path.with_suffix(".other")
                    replacement.write_bytes(byte_prefix)
                    replacement.replace(path)
                    self.assertEqual(server.read_rollout(path, cache, parser_type).total["total_tokens"], 1490)

    def test_panel_updates_after_matching_end_and_preserves_activity_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "sessions"
            root.mkdir()
            path = root / f"rollout-{SID}.jsonl"
            path.write_text(META + START)
            readers = ({"thread": SID}, {"mode": "overview"})
            previous = [server.panel_stats(home, {**args, "settled": True}) for args in readers]
            item = json.loads(snap(100, 20))
            today = date.today()
            item["timestamp"] = f"{today}T07:00:00Z"
            with path.open("a") as stream:
                stream.write(json.dumps(item) + "\n" + rec("task_complete", turn_id="other"))
            live = server.panel_stats(home, {"thread": SID})
            self.assertEqual(live["turn"]["status"], "in_progress")
            self.assertEqual(live["total"]["total_tokens"], 120)
            for args, old in zip(readers, previous):
                refreshed = server.panel_stats(home, {**args, "settled": True, "revision": old["revision"]})
                self.assertEqual(refreshed, {"unchanged": True})
            with path.open("a") as stream:
                stream.write(rec("turn_aborted", turn_id="a") + rec("task_started", turn_id="b") + snap(180, 32))
            for args, old in zip(readers, previous):
                refreshed = server.panel_stats(home, {**args, "settled": True, "revision": old["revision"]})
                if args.get("mode") == "overview":
                    self.assertEqual(refreshed["tokens"], 120)
                    self.assertEqual(next(row["tokens"] for row in refreshed["activity"]
                                          if row["date"] == today.isoformat()), 120)
                else:
                    self.assertEqual(refreshed["total"]["total_tokens"], 120)
                    self.assertEqual(refreshed["turn"]["status"], "interrupted")
                self.assertNotEqual(refreshed["revision"], old["revision"])

    def test_archived_log_without_end_retains_recorded_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "archived_sessions"
            root.mkdir()
            (root / f"rollout-{SID}.jsonl").write_text(META + START + snap(100, 20))
            self.assertEqual(server.get_overview(home, settled=True)["archived"]["tokens"], 120)
            self.assertEqual(server.get_stats(home, SID, settled=True)["total"]["total_tokens"], 120)

    def test_daily_activity_uses_snapshot_deltas_and_archive_deduplication(self):
        def at(day, count):
            item = json.loads(snap(count, 0))
            item["timestamp"] = f"2026-12-{day:02}T01:00:00+01:00"
            return json.dumps(item) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            records = META + at(5, 100) + at(6, 125) + at(6, 125) + at(13, 190) + at(13, 300).rstrip()
            for folder in ("sessions", "archived_sessions"):
                directory = home / folder
                directory.mkdir()
                rollout = directory / f"rollout-{SID}.jsonl"
                rollout.write_text(records)
            # The copied archived entry wins without crediting the active copy again.
            st = rollout.stat()
            os.utime(rollout, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
            today = date(2026, 12, 6) + timedelta(weeks=51, days=2)
            first = server.get_overview(home, today=today)
            self.assertEqual(first["archived"]["tokens"], 190)
            self.assertEqual(len(first["activity"]), 51 * 7 + 3)
            self.assertEqual(first["activity"][0], {"date": "2026-12-06", "tokens": 25,
                                                   "models": [{"model": None, "tokens": 25}]})
            self.assertEqual(first["activity"][1], {"date": "2026-12-07", "tokens": 0, "models": []})
            self.assertEqual(first["activity"][7]["tokens"], 65)
            next_week = server.get_overview(home, today=today + timedelta(weeks=1))
            self.assertEqual(next_week["activity"][0], first["activity"][7])

    def test_daily_model_activity_across_window_and_ambiguous_turns(self):
        def snapshot(count, day, turn=None):
            item = json.loads(snap(count, 0))
            item["timestamp"] = f"2026-12-{day:02}T23:00:00Z"
            if turn:
                item["payload"]["turn_id"] = turn
            return json.dumps(item) + "\n"

        def context(turn, model):
            return json.dumps({"type": "turn_context", "payload": {"turn_id": turn, "model": model}}) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "sessions"
            root.mkdir()
            (root / f"rollout-{SID}.jsonl").write_text("".join([
                META, START, context("a", "model-a"), snapshot(10, 5), snapshot(20, 6), END,
                rec("task_started", turn_id="b"), context("b", "model-b"),
                snapshot(40, 6), snapshot(40, 6), snapshot(50, 6, "unknown"),
                rec("task_complete", turn_id="b"),
                rec("task_started", turn_id="c"), context("c", "model-a"), context("c", "model-b"), snapshot(60, 6),
            ]))
            today = date(2026, 12, 6) + timedelta(weeks=51)
            day = server.get_overview(home, today=today)["activity"][0]
            self.assertEqual(day["tokens"], 50)
            self.assertEqual({item["model"]: item["tokens"] for item in day["models"]},
                             {"model-a": 10, "model-b": 20, None: 20})

    def test_multi_call_without_double_count(self):
        got=server.parse(FIXTURE)
        self.assertEqual(got["turn"]["usage"],dict(zip(server.KEYS,(600,500,50,24,650))))
        self.assertEqual(got["total"]["total_tokens"],1490)

    def test_missing_and_active(self):
        self.assertIsNone(server.parse(FIXTURE+[START])["turn"]["usage"])
        got=server.parse(FIXTURE+[START,snap(1600,120),END.rstrip()])
        self.assertEqual(got["turn"]["status"],"in_progress")
        self.assertIsNone(got["turn"]["usage"]) # optional counter fell backwards, don't fabricate a delta
        self.assertIsNone(server.parse(FIXTURE+[START, END])["turn"]["usage"])
        self.assertIsNone(server.parse([snap(20,4)])["turn"])

    def test_optional_fields_stay_unknown_and_interrupt(self):
        raw=rec("token_count", info={"total_token_usage":{"input_tokens":15,"output_tokens":4}})
        got=server.parse([META,START,raw,rec("turn_aborted",turn_id="a")])
        self.assertEqual(got["turn"]["status"],"interrupted")
        self.assertEqual(got["turn"]["usage"]["total_tokens"],19)
        self.assertIsNone(got["turn"]["usage"]["cached_input_tokens"])

    def test_history_and_model_breakdown(self):
        def context(turn, model):
            return json.dumps({"type":"turn_context", "payload":{"turn_id":turn,"model":model}})+"\n"

        second = [rec("turn_started",turn_id="b"), context("b","gpt-6.2-sol"), snap(130,20),
                  context("b","gpt-6.2-astra"), snap(140,30), rec("turn_completed",turn_id="b")]
        active = [rec("task_started",turn_id="c"), context("c","gpt-6.2-astra"), snap(170,40)]
        got = server.parse([META, START, context("a","gpt-6.2-sol"), snap(100,10), END, *second, *active])
        self.assertEqual([x["usage"]["total_tokens"] for x in got["history"]],[110,60])
        self.assertEqual(got["history"][1]["models"],["gpt-6.2-astra","gpt-6.2-sol"])
        self.assertEqual(got["turn"]["number"],3)
        self.assertEqual(got["turn"]["usage"]["total_tokens"],40)
        self.assertEqual(got["model_usage"],[{"model":"gpt-6.2-sol","tokens":110},{"model":"gpt-6.2-astra","tokens":40},{"model":None,"tokens":60}])

    def test_overview_deduplicates_and_includes_index_only_archives(self):
        archive_id = "00000000-1111-2222-3333-444444444444"
        missing_id = "00000000-1111-2222-3333-555555555555"
        child_id = "00000000-1111-2222-3333-666666666666"
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for folder in ("sessions", "archived_sessions"):
                root = home / folder
                root.mkdir()
                (root / f"rollout-{SID}.jsonl").write_text(META + snap(100, 20) + rec("agent_message", text="x" * 140000) + snap(400, 20).rstrip())
            (home / "sessions" / f"rollout-{child_id}.jsonl").write_text(
                '{"type":"session_meta","payload":{"source":{"subagent":"review"}}}\n' + snap(999, 1)
            )
            database = sqlite3.connect(home / "state_5.sqlite")
            with database:
                database.execute("create table threads (id, title, name, archived, updated_at, source, tokens_used)")
                database.executemany("insert into threads values (?,?,?,?,?,?,?)", [
                    (SID, "Old title", "Current title", 1, 1796280000, "vscode", 100),
                    (archive_id, "Index only", None, 1, 1796280000, "cli", 80),
                    (missing_id, "No data", None, 0, 1796280000, "vscode", 0),
                ])
            database.close()
            got = server.get_overview(home)
            self.assertEqual(got["tokens"], 200)
            self.assertEqual(got["active"]["missing"], 1)
            self.assertEqual([row["id"] for row in got["active"]["sessions"]], [missing_id])
            self.assertEqual([row["title"] for row in got["archived"]["sessions"]], ["Current title", "Index only"])
            self.assertEqual([row["tokens"] for row in got["archived"]["sessions"]], [120, 80])
            self.assertIsNone(got["archived"]["sessions"][1]["usage"])
            self.assertEqual(got["archived"]["sessions"][0]["usage"]["input_tokens"], 100)

    def test_stdio_and_web(self):
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)
            archive=home/"archived_sessions";archive.mkdir()
            path=archive/("rollout-2026-12-03T00-00-00-"+SID+".jsonl")
            path.write_text("".join(FIXTURE))
            recs = [("initialize",{"protocolVersion":"2025-11-25"}),("tools/list",{}),
                    ("resources/read",{"uri":server.UI}),("tools/call",{"name":"open_token_counter"}),
                    ("tools/call",{"name":"read_token_counter","arguments":{"thread":"codex://threads/"+SID}})]
            payload="".join(json.dumps({"jsonrpc":"2.0","id":i,"method":key,"params":p})+"\n" for i,(key,p) in enumerate(recs))
            cmd=[sys.executable,str(server.HERE/"server.py"),"--codex-home",tmp]
            process=subprocess.run(cmd,input=payload,text=True,capture_output=True,check=True)
            init, tools, ui, launch, stats=[json.loads(s)["result"] for s in process.stdout.splitlines()]
            self.assertEqual(init["protocolVersion"],"2025-11-25")
            self.assertEqual(server.dispatch("server/discover", {}, home)["protocolVersion"], "2025-11-25")
            actions = {tool["name"]: tool for tool in tools["tools"]}
            self.assertEqual(actions["open_token_counter"]["_meta"]["openai/ui"]["entrypoints"], [{"type": "thread"}])
            self.assertEqual(actions["open_token_overview"]["_meta"]["openai/ui"]["entrypoints"], [{"type": "global"}])
            icon = actions["open_token_overview"]["icons"][0]
            self.assertTrue(icon["src"].startswith("data:image/png;base64,"))
            self.assertEqual(base64.b64decode(icon["src"].split(",", 1)[1]), (server.HERE / "assets/usage-icon.png").read_bytes())
            self.assertEqual(init["serverInfo"]["icons"], [icon])
            settings = init["capabilities"]["extensions"]["openai/settings"]
            self.assertIn(settings["readTool"], actions)
            self.assertIn(settings["updateTool"], actions)
            resource = server.dispatch("resources/read", {"uri":server.OVERVIEW}, home)["contents"][0]
            self.assertIn('data-view="overview"', resource["text"])
            self.assertIn("Token Counter(Codex)",ui["contents"][0]["text"])
            self.assertEqual(stats["_meta"]["tokenCounter"]["status"],"Archived")
            self.assertEqual(stats["_meta"]["tokenCounter"]["total"]["total_tokens"],1490)
            self.assertNotIn("1490",stats["content"][0]["text"])
            current = {"name": "read_token_counter", "arguments": {"mode": "current", "thread": SID}}
            for meta in ({}, {"threadId": "codex://threads/" + SID}, {"threadId": "11111111-1111-1111-1111-111111111111"}):
                result = server.dispatch("tools/call", {**current, "_meta": meta}, home)
                self.assertTrue(result["_meta"]["tokenCounter"]["unavailable"])
            result = server.dispatch("tools/call", {**current, "_meta": {"threadId": SID}}, home)
            self.assertEqual(result["_meta"]["tokenCounter"]["id"], SID)
            try:
                p=subprocess.Popen(cmd+["--web"],stdout=subprocess.PIPE,text=True)
                base=p.stdout.readline().split()[1]
                main=urlopen(base,timeout=4).read().decode()
                self.assertIn('data-transport="local"',main)
                req=Request(base+"stats?thread="+SID,headers={"X-Token-Counter":"local"})
                self.assertEqual(json.load(urlopen(req,timeout=4))["turn"]["usage"]["total_tokens"],650)
                overview = urlopen(base+"overview",timeout=4).read().decode()
                self.assertIn('data-view="overview"', overview)
                overview_req = Request(base+"stats?mode=overview", headers={"X-Token-Counter":"local"})
                self.assertEqual(json.load(urlopen(overview_req,timeout=4))["archived"]["tokens"],1490)
                with self.assertRaises(HTTPError):
                    urlopen(base+"stats?thread="+SID,timeout=4)
            finally:
                p.terminate();p.wait();p.stdout.close()

    def test_language_settings_are_shared_by_both_views(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            read = {"name": "settings.read"}
            labels = ["简体中文", "繁體中文", "English", "日本語", "Deutsch", "Español", "한국어"]
            settings = server.dispatch("tools/call", read, home)["structuredContent"]
            self.assertEqual(settings["schema"]["properties"]["language"]["enum"], labels)
            self.assertEqual(settings["values"]["language"], labels[0])
            for code, label in server.LOCALES["languages"]:
                update = {"name": "settings.update", "arguments": {"set": {"language": label}}}
                self.assertEqual(server.dispatch("tools/call", update, home)["structuredContent"]["values"]["language"], label)
                self.assertEqual(server.load_locale(home), code)
                for uri in (server.UI, server.OVERVIEW):
                    panel = server.dispatch("resources/read", {"uri": uri}, home)["contents"][0]["text"]
                    self.assertIn(f'data-locale="{code}"', panel)
                    self.assertIn(server.message("shares", code), panel)
                for _, label_key, *_ in server.THEMES["groups"]["activity"].values():
                    self.assertTrue(server.message(label_key, code))
                for args in ({"mode": "overview"}, {"thread": "invalid"}):
                    result = server.dispatch("tools/call", {"name": "read_token_counter", "arguments": args}, home)
                    data = result["_meta"]["tokenCounter"]
                    self.assertEqual(data["locale"], code)
                    if "thread" in args:
                        self.assertEqual(data["error"], server.message("invalid_link", code))
            with self.assertRaises(ValueError):
                server.dispatch("tools/call", {"name": "settings.update", "arguments": {"set": {"language": "other"}}}, home)
            self.assertEqual(server.load_locale(home), "ko")
            (home / server.PREFERENCES).write_text("{", encoding="utf-8")
            self.assertEqual(server.load_locale(home), "zh-CN")

    def test_theme_picker_settings_keep_custom_colors_and_frosting(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            defaults = server.load_theme(home)
            self.assertEqual(defaults, {"preset": "current", "base": "current", "colors": {}, "frosted": False})
            settings = server.dispatch("tools/call", {"name": "settings.read"}, home)["structuredContent"]
            self.assertIn({"kind": "tool", "tool": "open_token_theme"}, settings["layout"][0]["items"])
            self.assertEqual(settings["schema"]["properties"]["frosted"]["type"], "boolean")
            self.assertEqual(settings["values"]["preset"], "当前紫红（默认）")
            params = {"name": "set_token_theme", "arguments": {"preset": "custom", "base": "midnight",
                       "colors": {"page": "#123ABC", "archive_card": "#394261", "share_8": "#aabbcc",
                                  "activity_model_1": "#006655", "activity_heat_2": "#eba712",
                                  "activity_grid": "#0099CC", "activity_loader_left": "#aa3366",
                                  "activity_loader_center": "#33aa66", "activity_loader_right": "#3366aa"}, "frosted": True}}
            response = server.dispatch("tools/call", params, home)["_meta"]["tokenCounter"]["theme"]
            self.assertEqual(response["colors"]["page"], "#123abc")
            self.assertEqual(response["colors"]["activity_grid"], "#0099cc")
            self.assertTrue(response["frosted"])
            server.dispatch("tools/call", {"name": "settings.update", "arguments": {"set": {"preset": "樱雾"}}}, home)
            server.dispatch("tools/call", {"name": "settings.update", "arguments": {"set": {"frosted": False}}}, home)
            self.assertEqual(server.load_theme(home)["preset"], "sakura")
            self.assertEqual(server.load_theme(home)["colors"], response["colors"])
            server.dispatch("tools/call", {"name": "settings.update", "arguments": {"set": {"preset": "自定义"}}}, home)
            applied = server.dispatch("tools/call", {"name": "read_token_counter", "arguments": {"mode": "theme"}}, home)
            self.assertEqual(applied["_meta"]["tokenCounter"]["theme"], {**response, "frosted": False})
            panel = server.dispatch("resources/read", {"uri": server.OVERVIEW}, home)["contents"][0]["text"]
            initial_theme = re.search(r'<script type="application/json" id="initial-theme">(.*?)</script>', panel)
            self.assertEqual(json.loads(initial_theme[1]), {**response, "frosted": False})
            del params["arguments"]["colors"]["activity_model_1"]
            server.dispatch("tools/call", params, home)
            self.assertNotIn("activity_model_1", server.load_theme(home)["colors"])
            params["arguments"]["colors"]["page"] = "url(https://example.org)"
            with self.assertRaises(ValueError):
                server.dispatch("tools/call", params, home)
            self.assertEqual(server.load_locale(home), "zh-CN")


if __name__=="__main__":
    unittest.main()
