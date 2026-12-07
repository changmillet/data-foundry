"""Comprehensive offline unit tests for strictly read-only `reports/_fusion_lib`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_REPORTS_DIR = str(Path(__file__).resolve().parents[2])
if _REPORTS_DIR not in sys.path:
    sys.path.insert(0, _REPORTS_DIR)

from _fusion_lib import db, env, olca, retention, snapshot, verify  # noqa: E402

SYNTHETIC_OWNER_A = "11111111-2222-4333-8444-555555555555"
SYNTHETIC_OWNER_B = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class _FakeBackendPool:
    """In-memory fake console ReadOnlyPool for offline unit testing."""

    def __init__(
        self,
        responses: list[list[tuple[object, ...]]] | None = None,
        *,
        close_style: str = "close_all",
    ) -> None:
        self._responses = list(responses or [])
        self.queries: list[tuple[str, object]] = []
        self.closed_via: str | None = None
        if close_style == "close_all":
            self.close_all = self._close_all  # type: ignore[method-assign]
        elif close_style == "close":
            self.close = self._close  # type: ignore[method-assign]

    def query(self, sql: str, params: object = None) -> list[tuple[object, ...]]:
        self.queries.append((sql, params))
        if not self._responses:
            return []
        return self._responses.pop(0)

    def _close_all(self) -> None:
        self.closed_via = "close_all"

    def _close(self) -> None:
        self.closed_via = "close"


class _FakeConn:
    """In-memory fake psycopg connection for transaction read-only tests."""

    def __init__(self, tx_ro_value: str) -> None:
        self.executed: list[str] = []
        self._tx_ro_value = tx_ro_value

    def cursor(self) -> _FakeConn:
        return self

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str) -> None:
        self.executed.append(sql)

    def fetchone(self) -> tuple[str]:
        return (self._tx_ro_value,)


class EnvModuleTests(unittest.TestCase):
    def test_require_owner_user_id_normalizes_and_fails_closed(self) -> None:
        upper_uuid = SYNTHETIC_OWNER_A.upper()
        self.assertEqual(
            env.require_owner_user_id("TEST_OWNER_ID", cli_value=f"  {upper_uuid}  ", env={}),
            SYNTHETIC_OWNER_A,
        )
        self.assertEqual(
            env.require_owner_user_id(
                "TEST_OWNER_ID",
                env={"TEST_OWNER_ID": upper_uuid},
                expected_uuid=SYNTHETIC_OWNER_A,
            ),
            SYNTHETIC_OWNER_A,
        )
        with self.assertRaisesRegex(RuntimeError, "FAIL-CLOSED"):
            env.require_owner_user_id("TEST_OWNER_ID", env={})
        with self.assertRaisesRegex(RuntimeError, "invalid RFC-4122 UUID"):
            env.require_owner_user_id("TEST_OWNER_ID", cli_value="not-a-uuid", env={})
        with self.assertRaisesRegex(RuntimeError, "owner UUID mismatch"):
            env.require_owner_user_id(
                "TEST_OWNER_ID",
                cli_value=SYNTHETIC_OWNER_A,
                expected_uuid=SYNTHETIC_OWNER_B,
                env={},
            )

    def test_parse_dotenv_and_load_console_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            console_root = Path(tmp) / "tiangong-lca-data-console"
            sentinel = console_root / "workflows/database-change/adapters/layer0_cache.py"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text("# stub\n", encoding="utf-8")

            env_file = console_root / ".env.main.local"
            env_file.write_text(
                "# comment\n"
                "export SUPABASE_DB_READONLY_URL='postgresql://ro:synthetic@127.0.0.1:5432/db'\n"
                'CUSTOM_VAR="hello world" # inline\n'
                "PLAIN_VAL=42 # trailing comment\n",
                encoding="utf-8",
            )

            parsed = env.parse_dotenv_file(env_file)
            self.assertEqual(
                parsed["SUPABASE_DB_READONLY_URL"],
                "postgresql://ro:synthetic@127.0.0.1:5432/db",
            )
            self.assertEqual(parsed["PLAIN_VAL"], "42")

            loaded = env.load_console_env(console_root, base_env={"PLAIN_VAL": "override_kept"})
            self.assertEqual(loaded["PLAIN_VAL"], "override_kept")
            self.assertIn("SUPABASE_DB_READONLY_URL", loaded)

            summary = env.redact_env_summary(
                loaded, ("SUPABASE_DB_READONLY_URL", "PLAIN_VAL", "UNSET_KEY")
            )
            self.assertEqual(summary["SUPABASE_DB_READONLY_URL"], "<redacted>")
            self.assertEqual(summary["PLAIN_VAL"], "override_kept")
            self.assertEqual(summary["UNSET_KEY"], "<unset>")

    def test_workspace_and_console_autodetect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = Path(tmp)
            (ws_root / ".gitmodules").write_text("", encoding="utf-8")
            foundry_dir = ws_root / "foundry"
            (foundry_dir / "reports").mkdir(parents=True)
            (foundry_dir / "package.json").write_text("{}", encoding="utf-8")
            console_dir = ws_root / "tiangong-lca-data-console"
            sentinel = console_dir / "workflows/database-change/adapters/layer0_cache.py"
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text("# stub\n", encoding="utf-8")

            self.assertEqual(env.resolve_foundry_root(foundry_dir / "reports"), foundry_dir.resolve())
            self.assertEqual(env.resolve_workspace_root(foundry_dir, env={}), ws_root.resolve())
            self.assertEqual(
                env.resolve_console_root(workspace_root=ws_root, env={}),
                console_dir.resolve(),
            )
            with self.assertRaises(ValueError):
                env.resolve_task_workspace_dir("task-1", subdir="../escape", foundry_root=foundry_dir)

    def test_build_llm_subprocess_env_strict_allowlist_and_provider_scoping(self) -> None:
        source_env = {
            "PATH": "/usr/local/bin:/usr/bin",
            "HOME": "/Users/tester",
            "TMPDIR": "/tmp/foundry-test",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "LC_CTYPE": "UTF-8",
            "HTTPS_PROXY": "http://proxy.internal:8080",
            "NO_PROXY": "localhost,127.0.0.1",
            "OPENAI_API_KEY": "sk-test-openai",
            "CODEX_API_KEY": "codex-test-key",
            "ANTHROPIC_API_KEY": "sk-ant-test",
            "DEEPSEEK_API_KEY": "sk-ds-test",
            # Sensitive secrets that must NEVER be forwarded:
            "DATABASE_URL": "postgresql://admin:secret@db.internal:5432/postgres",
            "SUPABASE_DB_URL": "postgresql://admin:secret@db.internal:5432/postgres",
            "SUPABASE_DB_READONLY_URL": "postgresql://ro:secret@db.internal:5432/postgres",
            "SUPABASE_SERVICE_ROLE_KEY": "eyJhbGciOi-service-role",
            "SUPABASE_AUTH_ADMIN_TOKEN": "admin-token",
            "TIANGONG_LCA_ACCESS_TOKEN": "tg-access-token",
            "TIANGONG_LCA_SESSION_FILE": "/tmp/session.json",
            "GITHUB_TOKEN": "ghp_secret_token",
            "GH_TOKEN": "gho_secret_token",
            "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "AWS_SESSION_TOKEN": "aws-session",
            "PGPASSWORD": "pg-secret-password",
            "EDGEONE_SECRET_KEY": "eo-secret",
            "CUSTOM_UNLISTED_SECRET": "must-not-leak",
        }
        forbidden_keys = (
            "DATABASE_URL",
            "SUPABASE_DB_URL",
            "SUPABASE_DB_READONLY_URL",
            "SUPABASE_SERVICE_ROLE_KEY",
            "SUPABASE_AUTH_ADMIN_TOKEN",
            "TIANGONG_LCA_ACCESS_TOKEN",
            "TIANGONG_LCA_SESSION_FILE",
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "PGPASSWORD",
            "EDGEONE_SECRET_KEY",
            "CUSTOM_UNLISTED_SECRET",
        )

        base_only = env.build_llm_subprocess_env(source_env)
        for kept in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "HTTPS_PROXY", "NO_PROXY"):
            self.assertEqual(base_only[kept], source_env[kept])
        for secret_key in (*forbidden_keys, "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"):
            self.assertNotIn(secret_key, base_only)

        codex_env = env.build_llm_subprocess_env(source_env, provider="codex")
        self.assertEqual(codex_env["OPENAI_API_KEY"], "sk-test-openai")
        self.assertEqual(codex_env["CODEX_API_KEY"], "codex-test-key")
        self.assertNotIn("ANTHROPIC_API_KEY", codex_env)
        self.assertNotIn("DEEPSEEK_API_KEY", codex_env)
        for secret_key in forbidden_keys:
            self.assertNotIn(secret_key, codex_env)

        claude_env = env.build_llm_subprocess_env(source_env, provider="claude")
        self.assertEqual(claude_env["ANTHROPIC_API_KEY"], "sk-ant-test")
        self.assertNotIn("OPENAI_API_KEY", claude_env)
        self.assertNotIn("DEEPSEEK_API_KEY", claude_env)
        for secret_key in forbidden_keys:
            self.assertNotIn(secret_key, claude_env)

        deepseek_env = env.build_llm_subprocess_env(source_env, provider="deepseek")
        self.assertEqual(deepseek_env["DEEPSEEK_API_KEY"], "sk-ds-test")
        self.assertNotIn("OPENAI_API_KEY", deepseek_env)
        self.assertNotIn("ANTHROPIC_API_KEY", deepseek_env)
        for secret_key in forbidden_keys:
            self.assertNotIn(secret_key, deepseek_env)

        with self.assertRaises(ValueError):
            env.build_llm_subprocess_env(source_env, provider="unknown-provider")

    def test_report_scripts_enforce_minimal_llm_env_codex_readonly_and_fetch_timeouts(self) -> None:
        reports_root = Path(__file__).resolve().parents[2]

        def load_script(module_name: str, rel_path: str) -> object:
            script_path = reports_root / rel_path
            script_dir = str(script_path.parent)
            spec = importlib.util.spec_from_file_location(module_name, script_path)
            self.assertIsNotNone(spec)
            assert spec is not None and spec.loader is not None
            saved_path = list(sys.path)
            saved_mods = dict(sys.modules)
            try:
                sys.path = [script_dir, str(reports_root), *saved_path]
                for sibling_mod in (
                    "_common",
                    "_db",
                    "zh_p1_snapshot_and_profile",
                    "zh_p2_glossary_and_rules",
                ):
                    sys.modules.pop(sibling_mod, None)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
            finally:
                sys.path[:] = saved_path
                for name in list(sys.modules):
                    if name not in saved_mods:
                        sys.modules.pop(name, None)
                sys.modules.update(saved_mods)

        poisoned_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/tmp/home",
            "TMPDIR": "/tmp",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "C.UTF-8",
            "OPENAI_API_KEY": "sk-openai-ok",
            "ANTHROPIC_API_KEY": "sk-anthropic-ok",
            "DATABASE_URL": "postgresql://secret",
            "TIANGONG_LCA_ACCESS_TOKEN": "tg-token-secret",
            "GITHUB_TOKEN": "ghp-secret",
            "SUPABASE_SERVICE_ROLE_KEY": "sb-service-role-secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
        }
        sensitive_keys = (
            "DATABASE_URL",
            "TIANGONG_LCA_ACCESS_TOKEN",
            "GITHUB_TOKEN",
            "SUPABASE_SERVICE_ROLE_KEY",
            "AWS_SECRET_ACCESS_KEY",
        )

        # 1. Both zh_p2_translate_full_context scripts strip sensitive tokens via strict allowlist.
        for mod_name, rel in (
            ("_test_uslci_zh_p2", "uslci-fusion/zh_p2_translate_full_context.py"),
            ("_test_bafu_zh_p2", "bafu-fusion/zh_p2_translate_full_context.py"),
        ):
            mod = load_script(mod_name, rel)
            with mock.patch.dict(os.environ, poisoned_env, clear=True):
                cleaned = mod.sanitized_env()  # type: ignore[attr-defined]
            self.assertEqual(cleaned["PATH"], "/usr/bin:/bin")
            self.assertEqual(cleaned["LC_ALL"], "C.UTF-8")
            for k in sensitive_keys:
                self.assertNotIn(k, cleaned, f"{rel} leaked {k}")

        # 2. b4_ai_ef_matcher enforces minimal env allowlist, `codex -s read-only`, and bounded retry.
        matcher = load_script("_test_b4_ai_ef_matcher", "uslci-fusion/b4_ai_ef_matcher.py")
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "codex_out.txt"
            captured_calls: list[tuple[list[str], dict[str, str]]] = []

            def fake_codex_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                captured_calls.append((list(cmd), dict(kwargs["env"])))  # type: ignore[arg-type]
                if len(captured_calls) == 1:
                    return subprocess.CompletedProcess(cmd, 1, "", "transient rate limit")
                out_file.write_text('[{"source_flow_id":"f1","canonical_id":null}]', encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with (
                mock.patch.dict(os.environ, poisoned_env, clear=True),
                mock.patch.object(matcher.subprocess, "run", side_effect=fake_codex_run),  # type: ignore[attr-defined]
                mock.patch.object(matcher.time, "sleep"),  # type: ignore[attr-defined]
            ):
                result = matcher.call_codex("test prompt", out_file, max_attempts=2, retry_delay_s=0.0)  # type: ignore[attr-defined]
            self.assertIn("f1", result)
            self.assertEqual(len(captured_calls), 2)
            codex_cmd, codex_env = captured_calls[0]
            self.assertIn("-s", codex_cmd)
            self.assertEqual(codex_cmd[codex_cmd.index("-s") + 1], "read-only")
            self.assertEqual(codex_env.get("OPENAI_API_KEY"), "sk-openai-ok")
            self.assertNotIn("ANTHROPIC_API_KEY", codex_env)
            for k in sensitive_keys:
                self.assertNotIn(k, codex_env)

            claude_calls: list[dict[str, str]] = []

            def fake_claude_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                claude_calls.append(dict(kwargs["env"]))  # type: ignore[arg-type]
                if len(claude_calls) == 1:
                    return subprocess.CompletedProcess(cmd, 1, "", "transient 529")
                return subprocess.CompletedProcess(cmd, 0, '[{"source_flow_id":"f1","approve":false}]', "")

            with (
                mock.patch.dict(os.environ, poisoned_env, clear=True),
                mock.patch.object(matcher.subprocess, "run", side_effect=fake_claude_run),  # type: ignore[attr-defined]
                mock.patch.object(matcher.time, "sleep"),  # type: ignore[attr-defined]
            ):
                claude_out = matcher.call_claude("audit prompt", max_attempts=2, retry_delay_s=0.0)  # type: ignore[attr-defined]
            self.assertIn("approve", claude_out)
            self.assertEqual(len(claude_calls), 2)
            self.assertEqual(claude_calls[0].get("ANTHROPIC_API_KEY"), "sk-anthropic-ok")
            self.assertNotIn("OPENAI_API_KEY", claude_calls[0])
            for k in sensitive_keys:
                self.assertNotIn(k, claude_calls[0])

        # 3. zh_p4_execute_zero_sql_waves emits AbortSignal.timeout(...) on every fetch path.
        zh_p4 = load_script("_test_zh_p4", "uslci-fusion/zh_p4_execute_zero_sql_waves.py")
        with tempfile.TemporaryDirectory() as tmp:
            js_path = zh_p4.write_edge_runner_js(Path(tmp))  # type: ignore[attr-defined]
            js_text = js_path.read_text(encoding="utf-8")
            self.assertIn("AbortSignal.timeout(30_000)", js_text)
            self.assertIn("withFetchTimeout(input, init, 30_000)", js_text)
            self.assertIn("withFetchTimeout(input, init, 60_000)", js_text)
            self.assertNotIn("globalThis.fetch(input, init)", js_text)
            syntax_check = subprocess.run(
                ["node", "--check", str(js_path)],
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(syntax_check.returncode, 0, syntax_check.stderr)


class DbModuleTests(unittest.TestCase):
    def test_readonly_sql_guard_permits_select_and_blocks_dml(self) -> None:
        self.assertIn("SELECT", db.assert_readonly_sql("SELECT count(*) FROM public.processes;"))
        self.assertIn("WITH", db.assert_readonly_sql("WITH x AS (SELECT 1) SELECT * FROM x"))
        self.assertIn("SHOW", db.assert_readonly_sql("SHOW transaction_read_only"))
        # Literal strings containing DML words or comment tokens are safe inside SELECT.
        db.assert_readonly_sql("SELECT 'DELETE UPDATE INSERT' AS note")
        db.assert_readonly_sql("SELECT 'a /* b -- c' AS note FROM public.flows WHERE id = $1")
        db.assert_readonly_sql("SELECT 'it''s -- still a string' AS note")
        db.assert_readonly_sql("/* leading comment */ SELECT 1 -- trailing comment")
        db.assert_readonly_sql("SELECT $$DELETE -- /* safe literal$$ AS note")

        for forbidden in (
            "INSERT INTO public.flows VALUES (1)",
            "UPDATE public.processes SET state_code = 0",
            "DELETE FROM public.sources WHERE id = 'x'",
            "DROP TABLE public.processes",
            "WITH x AS (DELETE FROM public.flows RETURNING id) SELECT * FROM x",
            "SELECT 1; DELETE FROM public.flows",
            "ALTER TABLE public.flows ADD COLUMN x text",
            "CREATE TABLE tmp_x (id int)",
            # Comment tokens inside literals must never swallow subsequent mutating SQL.
            "SELECT '--'; DELETE FROM flows",
            "SELECT '/*'; DROP TABLE processes; --*/",
            "SELECT $$--$$; DELETE FROM flows",
            "SELECT $q$/*$q$; DROP TABLE processes; */",
            'SELECT "col--"; DELETE FROM flows',
            "SELECT E'\\'--'; DELETE FROM flows",
            # Unterminated or nested comments/literals fail closed.
            "SELECT /* unterminated",
            "SELECT /* outer /* nested */ still */ 1",
            "SELECT 1 */",
            "SELECT 'unterminated",
            "SELECT $$unterminated",
            "SELECT E'unterminated\\'",
            'SELECT "unterminated',
        ):
            with self.assertRaises(db.ReadOnlyViolationError, msg=forbidden):
                db.assert_readonly_sql(forbidden)

    def test_readonly_pool_wrapper_close_variants_and_context_manager(self) -> None:
        backend_a = _FakeBackendPool([[(42,)]], close_style="close_all")
        with db.ReadOnlyPool(backend_a) as pool:
            self.assertEqual(pool.query("SELECT 42"), [(42,)])
            with self.assertRaises(db.ReadOnlyViolationError):
                pool.query("DELETE FROM public.flows")
        self.assertEqual(backend_a.closed_via, "close_all")
        with self.assertRaises(RuntimeError):
            pool.query("SELECT 1")

        backend_b = _FakeBackendPool([], close_style="close")
        pool_b = db.ReadOnlyPool(backend_b)
        pool_b.close_all()
        self.assertEqual(backend_b.closed_via, "close")

        backend_c = _FakeBackendPool([], close_style="none")
        pool_c = db.ReadOnlyPool(backend_c)
        pool_c.close()  # Must not raise AttributeError.

    def test_readonly_proof_and_connection_guard(self) -> None:
        ok_conn = _FakeConn("on")
        self.assertEqual(db.verify_connection_readonly_transaction(ok_conn), "on")
        self.assertEqual(
            ok_conn.executed,
            ["BEGIN TRANSACTION READ ONLY", "SHOW transaction_read_only"],
        )
        bad_conn = _FakeConn("off")
        with self.assertRaises(db.ReadOnlyViolationError):
            db.verify_connection_readonly_transaction(bad_conn)

        pool_ok = db.ReadOnlyPool(_FakeBackendPool([[("postgres", "ro_user", "on", "on", 1234)]]))
        proof = db.collect_readonly_proof(pool_ok)
        self.assertEqual(proof["transaction_read_only"], "on")
        self.assertEqual(proof["max_command_audit_log_id"], 1234)

        pool_bad = db.ReadOnlyPool(_FakeBackendPool([[("postgres", "rw_user", "off", "off", 1234)]]))
        with self.assertRaises(db.ReadOnlyViolationError):
            db.collect_readonly_proof(pool_bad)

    def test_verify_zero_owner_mutations(self) -> None:
        responses = [[(0,)]] + [[(0,)] for _ in db.DATASET_TABLES]
        pool = db.ReadOnlyPool(_FakeBackendPool(responses))
        res = db.verify_zero_owner_mutations(
            pool,
            before_audit_id=100,
            after_audit_id=105,
            owner_uid=SYNTHETIC_OWNER_A,
        )
        self.assertEqual(res["status"], "PASS_ZERO_OWNER_MUTATIONS")
        self.assertEqual(res["global_audit_delta"], 5)
        self.assertEqual(res["owner_target_audit_rows_total"], 0)

        mutated_responses = [[(0,)], [(2,)]] + [[(0,)] for _ in db.DATASET_TABLES[1:]]
        pool_mut = db.ReadOnlyPool(_FakeBackendPool(mutated_responses))
        res_mut = db.verify_zero_owner_mutations(
            pool_mut,
            before_audit_id=100,
            after_audit_id=105,
            owner_uid=SYNTHETIC_OWNER_A,
        )
        self.assertEqual(res_mut["status"], "FAIL_OWNER_MUTATIONS_DETECTED")
        self.assertEqual(res_mut["owner_target_audit_rows_total"], 2)

        with self.assertRaises(ValueError):
            db.verify_zero_owner_mutations(
                pool,
                before_audit_id=100,
                after_audit_id=100,
                owner_uid=SYNTHETIC_OWNER_A,
                tables=("not_a_real_table",),
            )

    def test_type_safe_sql_helpers(self) -> None:
        # text[] / ARRAY must use cardinality(), never length(text[]).
        arr_sql = db.search_text_nonempty_sql("ARRAY")
        self.assertEqual(arr_sql, "(search_text IS NOT NULL AND cardinality(search_text) > 0)")
        self.assertNotIn("length(", arr_sql)
        self.assertEqual(
            db.search_text_nonempty_sql("text[]"),
            "(search_text IS NOT NULL AND cardinality(search_text) > 0)",
        )
        scalar_sql = db.search_text_nonempty_sql("text")
        self.assertEqual(scalar_sql, "(search_text IS NOT NULL AND length(search_text::text) > 0)")

        self.assertEqual(
            db.json_eq_ordered_sql(),
            "(json::jsonb = json_ordered::jsonb)",
        )
        with self.assertRaises(ValueError):
            db.search_text_nonempty_sql("ARRAY", column_name="search_text; DROP TABLE x")


class SnapshotModuleTests(unittest.TestCase):
    def test_helpers_and_atomic_io(self) -> None:
        self.assertEqual(snapshot.ensure_list(None), [])
        self.assertEqual(snapshot.ensure_list({"a": 1}), [{"a": 1}])
        self.assertEqual(snapshot.ensure_list([1, 2]), [1, 2])

        lang_node = [
            {"@xml:lang": "zh", "#text": "电力"},
            {"@xml:lang": "en", "#text": "Electricity"},
        ]
        self.assertEqual(snapshot.get_lang_text(lang_node, "en"), "Electricity")
        self.assertEqual(snapshot.get_lang_text(lang_node, "zh"), "电力")
        self.assertEqual(snapshot.get_lang_text(lang_node, "de", fallback_any=False), "")
        self.assertEqual(snapshot.get_lang_text(lang_node, "de", fallback_any=True), "电力")

        doc = {
            "a": {
                "@type": "Flow Data Set",
                "@refObjectId": SYNTHETIC_OWNER_A.upper(),
                "@version": "01.00.000",
            },
            "b": [
                {
                    "nested": {
                        "@type": "Source data set",
                        "@refObjectId": SYNTHETIC_OWNER_B,
                        "@version": "00.00.001",
                    }
                }
            ],
        }
        refs = list(snapshot.iter_tidas_refs(doc))
        self.assertEqual(
            refs,
            [
                ("flow data set", SYNTHETIC_OWNER_A, "01.00.000"),
                ("source data set", SYNTHETIC_OWNER_B, "00.00.001"),
            ],
        )
        self.assertEqual(snapshot.REF_TYPE_TO_TABLE[refs[0][0]], "flows")
        self.assertEqual(snapshot.REF_TYPE_TO_TABLE[refs[1][0]], "sources")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "data.json"
            snapshot.write_json_atomic(p, {"b": 2, "a": 1})
            self.assertEqual(p.read_text(encoding="utf-8"), '{\n  "a": 1,\n  "b": 2\n}\n')
            self.assertEqual(len(snapshot.sha256_file(p)), 64)

            gz_path = Path(tmp) / "rows.jsonl.gz"
            with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                fh.write('{"id": 1}\n\n{"id": 2}\n')
            self.assertEqual(snapshot.load_jsonl_gz(gz_path), [{"id": 1}, {"id": 2}])
            self.assertEqual(snapshot.load_jsonl_gz(Path(tmp) / "missing.jsonl.gz"), [])


class OlcaModuleTests(unittest.TestCase):
    def test_rpc_success_and_error(self) -> None:
        class _Resp(io.BytesIO):
            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        seen_payloads: list[dict[str, object]] = []

        def ok_opener(req: object, timeout: int = 0) -> _Resp:
            data = getattr(req, "data")
            seen_payloads.append(json.loads(data.decode("utf-8")))
            return _Resp(b'{"jsonrpc": "2.0", "id": 1, "result": {"ok": true}}')

        result = olca.rpc("http://localhost:8095", "data/get", {"@id": "p1"}, opener=ok_opener)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(seen_payloads[0]["method"], "data/get")

        def err_opener(req: object, timeout: int = 0) -> _Resp:
            return _Resp(b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}}')

        with self.assertRaisesRegex(RuntimeError, "boom"):
            olca.rpc("http://localhost:8095", "data/get", opener=err_opener)

    def test_resolve_allocation_method_defaults_to_physical(self) -> None:
        self.assertEqual(olca.resolve_allocation_method(None), "PHYSICAL_ALLOCATION")
        self.assertEqual(olca.resolve_allocation_method(""), "PHYSICAL_ALLOCATION")
        self.assertEqual(olca.resolve_allocation_method("NONE"), "PHYSICAL_ALLOCATION")
        self.assertEqual(
            olca.resolve_allocation_method("USE_DEFAULT_ALLOCATION", process_default=None),
            "PHYSICAL_ALLOCATION",
        )
        self.assertEqual(
            olca.resolve_allocation_method("USE_DEFAULT_ALLOCATION", process_default="NONE"),
            "PHYSICAL_ALLOCATION",
        )
        self.assertEqual(
            olca.resolve_allocation_method(
                "USE_DEFAULT_ALLOCATION", process_default="ECONOMIC_ALLOCATION"
            ),
            "ECONOMIC_ALLOCATION",
        )
        self.assertEqual(olca.resolve_allocation_method("CAUSAL_ALLOCATION"), "CAUSAL_ALLOCATION")
        self.assertEqual(olca.resolve_allocation_method("NO_ALLOCATION"), "NO_ALLOCATION")
        with self.assertRaises(ValueError):
            olca.resolve_allocation_method("INVALID_MODE")

    def test_normalize_reference_flow_amount_scaling(self) -> None:
        # 1.0 MWh -> 3600.0 MJ
        self.assertAlmostEqual(
            olca.normalize_reference_flow_amount(1.0, source_unit="MWh", reference_unit="MJ"),
            3600.0,
        )
        # 1.0 short ton -> 907.18474 kg
        self.assertAlmostEqual(
            olca.normalize_reference_flow_amount(1.0, source_unit="sh tn", reference_unit="kg"),
            907.18474,
        )
        # Flow property conversion: 1.0 L (0.001 m3) at density 1000 kg/m3 (fp_factor = 0.001 m3/kg) -> 1.0 kg
        self.assertAlmostEqual(
            olca.normalize_reference_flow_amount(
                1.0,
                unit_conversion_factor=0.001,
                flow_property_factor=0.001,
            ),
            1.0,
        )
        # Fail closed on invalid factors / NaN
        with self.assertRaises(ValueError):
            olca.normalize_reference_flow_amount(1.0, unit_conversion_factor=0.0)
        with self.assertRaises(ValueError):
            olca.normalize_reference_flow_amount(1.0, flow_property_factor=-1.0)
        with self.assertRaises(ValueError):
            olca.normalize_reference_flow_amount(float("nan"))

    def test_extract_key_lci(self) -> None:
        flow_values = [
            {
                "amount": 12.5,
                "enviFlow": {"flow": {"name": "Carbon dioxide", "category": "Emission/air"}},
            },
            {
                "amount": 0.5,
                "enviFlow": {"flow": {"name": "Methane", "category": "Emission/air/urban"}},
            },
            {
                "amount": -3.0,
                "enviFlow": {"flow": {"name": "Water, fresh", "category": "Resource/in water"}},
            },
            {
                "amount": 0.0,
                "enviFlow": {"flow": {"name": "Sulfur dioxide", "category": "Emission/air"}},
            },
        ]
        totals, nonzero = olca.extract_key_lci(flow_values)
        self.assertEqual(nonzero, 3)
        self.assertAlmostEqual(totals["CO2_air_kg"], 12.5)
        self.assertAlmostEqual(totals["CH4_air_kg"], 0.5)
        self.assertAlmostEqual(totals["Water_resource_kg"], -3.0)


class VerifyModuleTests(unittest.TestCase):
    def test_canon_sha_and_stratified_readback(self) -> None:
        self.assertEqual(
            verify.canon_sha({"b": [1, 2], "a": "x"}),
            verify.canon_sha({"a": "x", "b": [1, 2]}),
        )
        local_docs = {
            ("processes", "p1"): {"processDataSet": {"id": "p1", "v": 1}},
            ("flows", "f1"): {"flowDataSet": {"id": "f1", "v": 2}},
            ("flows", "f2"): {"flowDataSet": {"id": "f2", "v": 3}},
        }
        entries = {
            "processes": [{"id": "p1", "version": "01.00.000"}],
            "flows": [
                {"id": "f1", "version": "01.00.000"},
                {"id": "f2", "version": "01.00.000"},
            ],
            "sources": [],
            "contacts": [],
        }

        # Exact match
        pool_ok = db.ReadOnlyPool(
            _FakeBackendPool(
                [
                    [("p1", "01.00.000", {"processDataSet": {"v": 1, "id": "p1"}})],
                    [
                        ("f1", "01.00.000", {"flowDataSet": {"id": "f1", "v": 2}}),
                        ("f2", "01.00.000", {"flowDataSet": {"id": "f2", "v": 3}}),
                    ],
                ]
            )
        )
        res_ok = verify.verify_stratified_readback(
            pool_ok,
            owner_uid=SYNTHETIC_OWNER_A,
            entries_by_table=entries,
            load_local_doc=lambda tbl, e: local_docs[(tbl, str(e["id"]))],
        )
        self.assertEqual(res_ok["status"], "PASS")
        self.assertEqual(res_ok["checked"], 3)
        self.assertEqual(res_ok["diffs_count"], 0)

        # Detect both sha_mismatch and missing_in_db
        pool_bad = db.ReadOnlyPool(
            _FakeBackendPool(
                [
                    [("p1", "01.00.000", {"processDataSet": {"id": "p1", "v": 999}})],
                    [("f1", "01.00.000", {"flowDataSet": {"id": "f1", "v": 2}})],
                ]
            )
        )
        res_bad = verify.verify_stratified_readback(
            pool_bad,
            owner_uid=SYNTHETIC_OWNER_A,
            entries_by_table=entries,
            load_local_doc=lambda tbl, e: local_docs[(tbl, str(e["id"]))],
        )
        self.assertEqual(res_bad["status"], "FAIL")
        self.assertEqual(res_bad["diffs_count"], 2)
        reasons = {d["reason"] for d in res_bad["sample_diffs"]}
        self.assertEqual(reasons, {"sha_mismatch", "missing_in_db"})

        md = verify.render_report_skeleton(
            "Sample Report",
            metadata={"Owner": SYNTHETIC_OWNER_A},
            sections=[("Summary", verify.render_markdown_table(["K", "V"], [["a", "1"]]))],
        )
        self.assertIn("# Sample Report", md)
        self.assertIn("| K | V |", md)


class RetentionModuleTests(unittest.TestCase):
    def test_readonly_inventory_groups_and_never_deletes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            ws_root = repo_root / ".foundry" / "workspaces"
            active_tasks = repo_root / "tasks" / "active"
            active_tasks.mkdir(parents=True)
            (active_tasks / "demo-active-20261205.md").write_text(
                "Workspace: .foundry/workspaces/demo-active-20261205/\n",
                encoding="utf-8",
            )

            now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
            old_ts = (now - timedelta(days=40)).timestamp()
            recent_ts = (now - timedelta(days=2)).timestamp()

            # 1. Active locked workspace
            d_locked = ws_root / "locked-run-20261101"
            d_locked.mkdir(parents=True)
            (d_locked / "run-lock.json").write_text('{"pid": 123}', encoding="utf-8")
            os.utime(d_locked / "run-lock.json", (old_ts, old_ts))
            os.utime(d_locked, (old_ts, old_ts))

            # 2. Active task workspace
            d_active = ws_root / "demo-active-20261205"
            d_active.mkdir(parents=True)
            (d_active / "summary_report.json").write_text("{}", encoding="utf-8")
            os.utime(d_active / "summary_report.json", (old_ts, old_ts))
            os.utime(d_active, (old_ts, old_ts))

            # 3. Stale candidate requiring manual evidence review
            d_stale = ws_root / "old-import-20261001"
            d_stale.mkdir(parents=True)
            (d_stale / "audit.md").write_text("# evidence\n", encoding="utf-8")
            os.utime(d_stale / "audit.md", (old_ts, old_ts))
            os.utime(d_stale, (old_ts, old_ts))

            # 4. Recent workspace
            d_recent = ws_root / "recent-check-20261205"
            d_recent.mkdir(parents=True)
            (d_recent / "notes.txt").write_text("hi", encoding="utf-8")
            os.utime(d_recent / "notes.txt", (recent_ts, recent_ts))
            os.utime(d_recent, (recent_ts, recent_ts))

            report = retention.inventory_workspaces(
                ws_root,
                repo_root=repo_root,
                now=now,
                stale_days=14,
            )
            self.assertTrue(report["read_only"])
            self.assertEqual(report["actions_taken"], [])
            self.assertEqual(report["directory_count"], 4)
            self.assertEqual(report["active_protected_count"], 2)
            self.assertEqual(report["manual_review_candidate_count"], 1)

            by_name = {d["name"]: d for d in report["directories"]}
            self.assertEqual(by_name["locked-run-20261101"]["disposition_hint"], "retain_active_lock")
            self.assertEqual(by_name["demo-active-20261205"]["disposition_hint"], "retain_active_task")
            self.assertEqual(
                by_name["old-import-20261001"]["disposition_hint"],
                "manual_review_preserve_evidence_first",
            )
            self.assertEqual(by_name["recent-check-20261205"]["disposition_hint"], "retain_recent_activity")

            md = retention.render_retention_markdown(report)
            self.assertIn("strictly read-only", md)
            self.assertIn("old-import-20261001", md)

            # Confirm strictly zero deletions occurred.
            self.assertTrue(d_locked.is_dir())
            self.assertTrue(d_active.is_dir())
            self.assertTrue(d_stale.is_dir())
            self.assertTrue(d_recent.is_dir())


class BoundaryContractTests(unittest.TestCase):
    def test_fusion_lib_contains_zero_write_or_delete_primitives(self) -> None:
        lib_dir = Path(__file__).resolve().parents[1]
        forbidden_snippets = (
            "shutil.rmtree",
            "os.unlink",
            "os.remove",
            "os.rmdir",
            ".unlink(",
            ".rmdir(",
            "@tiangong-lca/cli/dist/src",
        )
        uuid_re = re.compile(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            re.IGNORECASE,
        )
        for py_file in sorted(lib_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            for snippet in forbidden_snippets:
                self.assertNotIn(
                    snippet,
                    text,
                    f"Forbidden snippet {snippet!r} found in {py_file.name}",
                )
            self.assertIsNone(
                uuid_re.search(text),
                f"Hardcoded UUID literal found in {py_file.name}",
            )


if __name__ == "__main__":
    unittest.main()
