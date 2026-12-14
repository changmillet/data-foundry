"""Reader selection controls using synthetic files and disconnected consumers only."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

REPORTS = Path(__file__).resolve().parents[2]
if str(REPORTS) not in sys.path:
    sys.path.insert(0, str(REPORTS))
from _fusion_lib import db, env  # noqa: E402

READER = "SUPABASE_DB_READONLY_URL"
WRITER = "SUPABASE_DB_URL"
READ = "postgresql://reader@fixture.invalid/postgres"
WRITE = "postgresql://writer@fixture.invalid/postgres"


def consumer_functions(relative: str, root: Path) -> dict:
    """Compile only the actual reader functions, never a report's business imports."""
    path = REPORTS / relative
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"load_console_env", "connect_readonly", "resolve_console_root",
             "_import_console_modules", "open_readonly_pool"}
    selected = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)]
    selected.extend(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names)
    scope = dict(Path=Path, os=os, sys=sys, Any=object, __file__=str(path), CONSOLE_ROOT=root)
    exec(compile(ast.fix_missing_locations(ast.Module(body=selected, type_ignores=[])), str(path), "exec"), scope)
    return scope


class ReaderBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        sentinel = self.root / "workflows/database-change/adapters/layer0_cache.py"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("# synthetic, never imported\n", encoding="utf-8")
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))

    def test_shared_reader_is_required_even_when_writer_is_present(self) -> None:
        for config in ({}, {WRITER: WRITE}, {WRITER: WRITE, READER: ""}, {READER: "  "}):
            with self.subTest(config_keys=list(config)), self.assertRaisesRegex(RuntimeError, READER):
                env.load_console_env(self.root, base_env=config)

    def test_shared_cleared_reader_and_writer_only_override_cannot_reload_defaults(self) -> None:
        (self.root / ".env.main.local").write_text(f"{READER}={READ}\n", encoding="utf-8")
        for config in ({READER: ""}, {READER: "  "}, {WRITER: WRITE}):
            for override in (False, True):
                with self.subTest(config_keys=list(config), override=override), self.assertRaisesRegex(RuntimeError, READER):
                    env.load_console_env(self.root, base_env=config, override_existing=override)

    def test_shared_offline_mapping_preserves_missing_reader_across_reload(self) -> None:
        first = env.load_console_env(self.root, base_env={WRITER: WRITE}, require_db_url=False)
        self.assertEqual(first.get(READER), "")
        (self.root / ".env.main.local").write_text(f"{READER}={READ}\n", encoding="utf-8")
        second = env.load_console_env(self.root, base_env=first, require_db_url=False)
        self.assertEqual(second.get(READER), "")

    def test_shared_valid_reader_from_selected_file_and_explicit_override(self) -> None:
        (self.root / ".env.main.local").write_text(f"{READER}={READ}\nOTHER=file\n", encoding="utf-8")
        self.assertEqual(env.load_console_env(self.root, base_env={})[READER], READ)
        selected = "postgresql://selected@fixture.invalid/postgres"
        self.assertEqual(env.load_console_env(self.root, base_env={READER: selected})[READER], selected)
        self.assertEqual(env.load_console_env(self.root, base_env={"OTHER": "ambient"}, override_existing=True)["OTHER"], "file")

    def test_shared_pool_refuses_before_backend_import_or_construction(self) -> None:
        with mock.patch.object(db, "_import_console_layer0_cache") as backend:
            with self.assertRaisesRegex(RuntimeError, READER):
                db.open_readonly_pool(console_root=self.root, env={WRITER: WRITE})
            backend.assert_not_called()

    def test_shared_pool_passes_explicit_reader_and_existing_pool_limits(self) -> None:
        adapter = SimpleNamespace(ReadOnlyPool=mock.Mock())
        with mock.patch.object(db, "_import_console_layer0_cache", return_value=adapter):
            pool, root = db.open_readonly_pool(console_root=self.root, env={READER: READ}, workers=2,
                                              statement_timeout_ms=1234, max_retries=1)
        self.assertEqual(root, self.root)
        args = adapter.ReadOnlyPool.call_args.kwargs
        self.assertEqual((args["env"][READER], args["workers"], args["statement_timeout_ms"], args["max_retries"]),
                         (READ, 2, 1234, 1))
        pool.close()

    def test_legacy_adapters_do_not_revive_reader_via_an_older_console_loader(self) -> None:
        for path in ("bafu-fusion/_db.py", "uslci-fusion/_common.py"):
            for config in ({WRITER: WRITE}, {WRITER: WRITE, READER: ""}, {WRITER: WRITE, READER: "  "}):
                with self.subTest(path=path, reader=config.get(READER)), mock.patch.dict(os.environ, config, clear=True):
                    (self.root / ".env").write_text(f"{READER}={READ}\n", encoding="utf-8")
                    scope = consumer_functions(path, self.root)
                    # Model the old Console loader that filled every empty value from defaults.
                    stale = SimpleNamespace(load_env=lambda _: {**config, READER: config.get(READER) or READ})
                    scope["_import_console_modules"] = mock.Mock(return_value=(SimpleNamespace(), stale))
                    with self.assertRaisesRegex(RuntimeError, READER):
                        scope["load_console_env"](self.root)

    def test_legacy_adapters_keep_offline_import_and_explicit_reader_pool(self) -> None:
        for path in ("bafu-fusion/_db.py", "uslci-fusion/_common.py"):
            with self.subTest(path=path), mock.patch.dict(os.environ, {READER: READ, "LCA_DATA_CONSOLE_ROOT": str(self.root)}, clear=True):
                scope = consumer_functions(path, self.root)
                adapter = SimpleNamespace(ReadOnlyPool=mock.Mock())
                loader = SimpleNamespace(load_env=lambda _: dict(os.environ))
                scope["_import_console_modules"] = mock.Mock(return_value=(adapter, loader))
                scope["open_readonly_pool"](workers=2, statement_timeout_ms=2345, max_retries=1)
                args = adapter.ReadOnlyPool.call_args.kwargs
                self.assertEqual((args["env"][READER], args["workers"], args["statement_timeout_ms"], args["max_retries"]),
                                 (READ, 2, 2345, 1))

    def test_legacy_pools_refuse_before_importing_or_constructing_a_backend(self) -> None:
        for path in ("bafu-fusion/_db.py", "uslci-fusion/_common.py"):
            with self.subTest(path=path), mock.patch.dict(os.environ, {WRITER: WRITE, "LCA_DATA_CONSOLE_ROOT": str(self.root)}, clear=True):
                scope = consumer_functions(path, self.root)
                backend = mock.Mock()
                scope["_import_console_modules"] = backend
                with self.assertRaisesRegex(RuntimeError, READER):
                    scope["open_readonly_pool"]()
                backend.assert_not_called()

    def test_direct_reader_loaders_preserve_clear_and_do_not_borrow_default_reader(self) -> None:
        for path in ("bafu-fusion/p4_generate_decisions_and_rehearsal.py", "bafu-fusion/p6_verify_and_report_v2.py"):
            (self.root / ".env.main.local").write_text(f"{READER}={READ}\n", encoding="utf-8")
            scope = consumer_functions(path, self.root)
            for config in ({READER: ""}, {WRITER: WRITE}):
                with self.subTest(path=path, config_keys=list(config)), mock.patch.dict(os.environ, config, clear=True):
                    with self.assertRaisesRegex(RuntimeError, READER):
                        scope["load_console_env"]()

    def test_direct_readers_missing_or_cleared_url_never_connect(self) -> None:
        for path in ("bafu-fusion/p4_generate_decisions_and_rehearsal.py", "bafu-fusion/p6_verify_and_report_v2.py"):
            scope = consumer_functions(path, self.root)
            scope["psycopg"] = SimpleNamespace(connect=mock.MagicMock())
            for config in ({WRITER: WRITE}, {READER: ""}, {READER: "  ", WRITER: WRITE}):
                with self.subTest(path=path, config_keys=list(config)), self.assertRaisesRegex(RuntimeError, READER):
                    scope["connect_readonly"](config)
            scope["psycopg"].connect.assert_not_called()

    def test_direct_readers_assert_default_and_effective_readonly_and_close_on_failure(self) -> None:
        for path in ("bafu-fusion/p4_generate_decisions_and_rehearsal.py", "bafu-fusion/p6_verify_and_report_v2.py"):
            for observations in ((('on',), ('off',)), (('off',), ('on',)), (None, ('on',)), (('on',), None)):
                with self.subTest(path=path, observations=observations):
                    scope = consumer_functions(path, self.root)
                    connection = mock.MagicMock()
                    cursor = connection.cursor.return_value.__enter__.return_value
                    cursor.fetchone.side_effect = observations
                    scope["psycopg"] = SimpleNamespace(connect=mock.Mock(return_value=connection))
                    with self.assertRaisesRegex(RuntimeError, "read.only"):
                        scope["connect_readonly"]({READER: READ})
                    connection.close.assert_called_once()

    def test_direct_readers_preserve_tls_timeouts_and_valid_read_connection(self) -> None:
        for path, timeout in (("bafu-fusion/p4_generate_decisions_and_rehearsal.py", 15),
                              ("bafu-fusion/p6_verify_and_report_v2.py", 20)):
            with self.subTest(path=path):
                scope = consumer_functions(path, self.root)
                connection = mock.MagicMock()
                cursor = connection.cursor.return_value.__enter__.return_value
                cursor.fetchone.side_effect = [('on',), ('on',)]
                scope["psycopg"] = SimpleNamespace(connect=mock.Mock(return_value=connection))
                self.assertIs(scope["connect_readonly"]({READER: READ, WRITER: WRITE, "LCA_DB_CA_FILE": "test-ca.pem"}), connection)
                args = scope["psycopg"].connect.call_args
                self.assertEqual(args.args, (READ,))
                self.assertEqual((args.kwargs["autocommit"], args.kwargs["prepare_threshold"], args.kwargs["sslmode"],
                                  args.kwargs["connect_timeout"], args.kwargs["sslrootcert"]),
                                 (True, None, "verify-full", timeout, str(self.root / "test-ca.pem")))
                commands = [c.args[0] for c in cursor.execute.call_args_list]
                self.assertIn("SHOW default_transaction_read_only;", commands)
                self.assertIn("SHOW transaction_read_only;", commands)
                self.assertEqual(commands[-3:], ["SHOW default_transaction_read_only;",
                                                "BEGIN TRANSACTION READ ONLY;",
                                                "SHOW transaction_read_only;"])
                connection.close.assert_not_called()
                if timeout == 20:
                    self.assertIn("SET statement_timeout = 300000;", commands)
                    self.assertEqual(args.kwargs["keepalives_count"], 3)

    def test_direct_readers_close_when_session_setup_raises(self) -> None:
        for path in ("bafu-fusion/p4_generate_decisions_and_rehearsal.py", "bafu-fusion/p6_verify_and_report_v2.py"):
            scope = consumer_functions(path, self.root)
            connection = mock.MagicMock()
            connection.cursor.return_value.__enter__.return_value.execute.side_effect = RuntimeError("synthetic setup refusal")
            scope["psycopg"] = SimpleNamespace(connect=mock.Mock(return_value=connection))
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "synthetic"):
                scope["connect_readonly"]({READER: READ})
            connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
