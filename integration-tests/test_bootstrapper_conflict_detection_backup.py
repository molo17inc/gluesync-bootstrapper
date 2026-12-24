"""Offline integration tests for Core Hub 2.3.4+ entity-level conflictDetection export, import, and two-phase restore."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import conflict_detection as cd
import create_all_entities as cae
import export_template_from_corehub as exp
import import_options
from automator_app import app
from automator_app.state import state


def _make_entity(
    entity_id: str,
    entity_name: str,
    src_schema: str,
    src_table: str,
    tgt_schema: str,
    tgt_table: str,
    conflict_detection_cfg=None,
    insert_conflict_strategy=None,
    target_custom_props=None,
):
    target_et = {
        "type": "Target",
        "allowedOperations": ["INSERT", "DELETE", "UPDATE", "TRUNCATE"],
        "snapshotWritingConcurrency": 1,
        "useBulkOperationsDuringCDC": False,
        "useBulkOperationsWhileSnapshot": False,
    }
    if conflict_detection_cfg is not None:
        target_et["conflictDetection"] = conflict_detection_cfg
    if insert_conflict_strategy is not None:
        target_et["insertConflictStrategy"] = insert_conflict_strategy
    return {
        "entityId": entity_id,
        "entityName": entity_name,
        "groupId": "_default",
        "agentEntities": [
            {
                "type": "SingleTable",
                "agentId": "src-agent",
                "entityType": {"type": "Source"},
                "table": {"id": 101, "schema": src_schema, "name": src_table, "type": "TABLE"},
                "columns": [{"id": 1, "tableId": 101, "name": "ID", "position": 1, "dataType": "INTEGER", "isPK": True, "isNullable": False}],
                "customProperties": {},
            },
            {
                "type": "SingleTable",
                "agentId": "tgt-agent",
                "entityType": target_et,
                "table": {"id": 202, "schema": tgt_schema, "name": tgt_table, "type": "TABLE"},
                "columns": [{"id": 2, "tableId": 202, "name": "ID", "position": 1, "dataType": "INTEGER", "isPK": True, "isNullable": False}],
                "customProperties": dict(target_custom_props or {}),
            },
        ],
    }


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _http_runtime_error(status_code: int, payload: dict) -> RuntimeError:
    cause = RuntimeError(f'HTTP {status_code}')
    cause.response = _FakeHttpResponse(status_code, payload)
    err = RuntimeError(f'Request failed with status {status_code}')
    err.__cause__ = cause
    return err


class TestConflictDetectionExport(unittest.TestCase):
    def test_default_none_is_omitted_for_pre_234_compatibility(self):
        ent = _make_entity(
            "e1", "items_a", "SCH_A", "ITEMS", "SCH_B", "ITEMS",
            conflict_detection_cfg={"mode": "NONE", "gluesyncOwnedColumns": [], "granularity": "ROW", "columnGroups": [], "reverseEntity": None, "conflictRateThresholdPercent": 20},
            insert_conflict_strategy="UPSERT",
        )
        schemas = exp.build_schemas_from_entities([ent], {})
        table_cfg = schemas["SCH_A"]["tables"]["custom"]["ITEMS"]
        target_cp = (table_cfg.get("customProperties") or {}).get("target") or {}
        self.assertNotIn("conflictDetection", target_cp)
        self.assertNotIn("insertConflictStrategy", target_cp)

    def test_active_conflict_detection_exports_all_nondefault_fields_and_resolves_reverse_name(self):
        ent = _make_entity(
            "e1", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS",
            conflict_detection_cfg={
                "mode": "BEFORE_IMAGE",
                "gluesyncOwnedColumns": ["GS_SYNC_TS"],
                "granularity": "COLUMN",
                "columnGroups": [["ADDR", "ZIP", "CITY"]],
                "conflictRateThresholdPercent": 35,
                "reverseEntity": {"pipelineId": "old-ba", "entityId": "old-e-ba", "sameDataConfirmed": True},
            },
            insert_conflict_strategy="SKIP",
            target_custom_props={},  # UI-configured entity: empty AE customProperties
        )
        def resolver(pid, eid):
            return 'items_ba' if (pid, eid) == ('old-ba', 'old-e-ba') else None
        schemas = exp.build_schemas_from_entities([ent], {}, resolve_reverse_name=resolver)
        target_cp = schemas["SCH_A"]["tables"]["custom"]["ITEMS"]["customProperties"]["target"]
        self.assertEqual(target_cp["insertConflictStrategy"], "SKIP")
        self.assertEqual(target_cp["conflictDetection"], {
            "mode": "BEFORE_IMAGE",
            "gluesyncOwnedColumns": ["GS_SYNC_TS"],
            "granularity": "COLUMN",
            "columnGroups": [["ADDR", "ZIP", "CITY"]],
            "conflictRateThresholdPercent": 35,
            "reverseEntity": {
                "pipelineId": "old-ba",
                "entityId": "old-e-ba",
                "sameDataConfirmed": True,
                "entityName": "items_ba",
            },
        })

    def test_default_subfields_are_stripped_on_export(self):
        ent = _make_entity(
            "e1", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS",
            conflict_detection_cfg={
                "mode": "BEFORE_IMAGE",
                "gluesyncOwnedColumns": [],
                "granularity": "ROW",
                "columnGroups": [],
                "reverseEntity": None,
                "conflictRateThresholdPercent": 20,
            },
        )
        schemas = exp.build_schemas_from_entities([ent], {})
        target_cp = schemas["SCH_A"]["tables"]["custom"]["ITEMS"]["customProperties"]["target"]
        self.assertEqual(target_cp["conflictDetection"], {"mode": "BEFORE_IMAGE"})


class TestConflictDetectionImport(unittest.TestCase):
    def test_single_pipeline_import_sets_entity_type_and_strips_stale_reverse_entity(self):
        custom_cfg = {
            "customProperties": {
                "target": {
                    "insertConflictStrategy": "SKIP",
                    "conflictDetection": {
                        "mode": "before_image",  # lowercase normalized to uppercase
                        "gluesyncOwnedColumns": ["GS_TS"],
                        "reverseEntity": {
                            "pipelineId": "p-ba",
                            "entityId": "e-ba",
                            "sameDataConfirmed": True,
                            "entityName": "items_ba",
                        },
                    },
                }
            }
        }
        run = SimpleNamespace(schema=SimpleNamespace(global_source_custom_properties={}, global_target_custom_properties={}))
        props = cae._table_properties(run, custom_cfg, "ITEMS")
        self.assertNotIn("conflictDetection", props.target)
        with patch.object(cd.logger, "warning") as warn_mock:
            target_et = cae._target_entity_type(props.target, None, None, props.udf_config, props.conflict_detection_cfg)
        self.assertEqual(target_et["conflictDetection"], {
            "mode": "BEFORE_IMAGE",
            "gluesyncOwnedColumns": ["GS_TS"],
        })
        self.assertTrue(warn_mock.called)
        self.assertIn("stripping reverseEntity", warn_mock.call_args[0][0])

    def test_multitable_import_applies_and_defers_conflict_detection(self):
        cb = SimpleNamespace(
            run=SimpleNamespace(
                grouped=False,
                ctx=SimpleNamespace(target_agent_id="tgt-1"),
            ),
            mt_entries=[],
            target_tables_properties={},
            target_tables=[],
            target_columns=[],
            mt_field_functions=None,
        )
        last_table_data = {
            "customProperties": {
                "target": {
                    "conflictDetection": {
                        "mode": "BEFORE_IMAGE",
                        "reverseEntity": {"pipelineId": "old-p", "entityId": "old-e"},
                    }
                }
            }
        }
        with patch.object(cae, "_legacy_chain_matrix", return_value=[]):
            with patch.object(cd.logger, "warning") as warn_mock:
                ent = cae._chain_target_entity(cb, "SCH.CHAIN_ENT", [], last_table_data)
            self.assertEqual(ent["entityType"]["conflictDetection"], {"mode": "BEFORE_IMAGE"})
            self.assertNotIn("conflictDetection", ent["customProperties"])
            self.assertTrue(warn_mock.called)
            self.assertIn("stripping reverseEntity", warn_mock.call_args[0][0])

            with import_options.use(import_options.ImportOptions(defer_conflict_detection=True)):
                ent_deferred = cae._chain_target_entity(cb, "SCH.CHAIN_ENT", [], last_table_data)
            self.assertNotIn("conflictDetection", ent_deferred["entityType"])

    def test_stripped_reverse_entity_warning_reaches_import_report(self):
        cd_cfg = {
            "mode": "BEFORE_IMAGE",
            "reverseEntity": {"pipelineId": "p-ba", "entityId": "e-ba", "sameDataConfirmed": True},
        }
        custom_cfg = {"customProperties": {"target": {"conflictDetection": dict(cd_cfg)}}}
        run = SimpleNamespace(schema=SimpleNamespace(global_source_custom_properties={}, global_target_custom_properties={}))
        props = cae._table_properties(run, custom_cfg, "ITEMS")
        options = import_options.ImportOptions()
        with import_options.use(options):
            with patch.object(cd.logger, "warning") as warn_mock:
                target_et = cae._target_entity_type(props.target, None, None, props.udf_config, props.conflict_detection_cfg)
                cae._target_entity_type(props.target, None, None, props.udf_config, props.conflict_detection_cfg)
        self.assertNotIn("reverseEntity", target_et["conflictDetection"])
        self.assertTrue(warn_mock.called)
        self.assertEqual(len(options.report.warnings), 1)
        self.assertIn("stripping reverseEntity (p-ba/e-ba)", options.report.warnings[0])
        self.assertIn(options.report.warnings[0], options.report.render())

        cb = SimpleNamespace(
            run=SimpleNamespace(grouped=False, ctx=SimpleNamespace(target_agent_id="tgt-1")),
            mt_entries=[],
            target_tables_properties={},
            target_tables=[],
            target_columns=[],
            mt_field_functions=None,
        )
        last_table_data = {"customProperties": {"target": {"conflictDetection": dict(cd_cfg)}}}
        mt_options = import_options.ImportOptions()
        with patch.object(cae, "_legacy_chain_matrix", return_value=[]):
            with import_options.use(mt_options):
                ent = cae._chain_target_entity(cb, "SCH.CHAIN_ENT", [], last_table_data)
        self.assertNotIn("reverseEntity", ent["entityType"]["conflictDetection"])
        self.assertEqual(len(mt_options.report.warnings), 1)
        self.assertIn("on 'SCH.CHAIN_ENT'", mt_options.report.warnings[0])

    def test_apply_for_immediate_import_without_reverse_entity_adds_no_report_warning(self):
        warnings = []
        target_et = {}
        cd.apply_for_immediate_import(target_et, {"mode": "BEFORE_IMAGE"}, warnings=warnings)
        self.assertEqual(target_et["conflictDetection"], {"mode": "BEFORE_IMAGE"})
        self.assertEqual(warnings, [])

    def test_normalize_for_hub_uppercases_mode(self):
        self.assertEqual(
            cd.normalize_for_hub({"mode": " before_image "}),
            {"mode": "BEFORE_IMAGE"},
        )

    def test_default_none_not_sent_to_hub_for_pre_234_compatibility(self):
        custom_cfg = {"customProperties": {"target": {"conflictDetection": {"mode": "NONE"}}}}
        run = SimpleNamespace(schema=SimpleNamespace(global_source_custom_properties={}, global_target_custom_properties={}))
        props = cae._table_properties(run, custom_cfg, "ITEMS")
        target_et = cae._target_entity_type(props.target, None, None, props.udf_config, props.conflict_detection_cfg)
        self.assertNotIn("conflictDetection", target_et)

    def test_defer_option_omits_conflict_detection_in_phase_1(self):
        custom_cfg = {"customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}}}
        run = SimpleNamespace(schema=SimpleNamespace(global_source_custom_properties={}, global_target_custom_properties={}))
        props = cae._table_properties(run, custom_cfg, "ITEMS")
        with import_options.use(import_options.ImportOptions(defer_conflict_detection=True)):
            target_et = cae._target_entity_type(props.target, None, None, props.udf_config, props.conflict_detection_cfg)
        self.assertNotIn("conflictDetection", target_et)
        self.assertNotIn("conflictDetection", props.target)


class TestConflictDetectionTwoPhaseRestore(unittest.TestCase):
    """Fake Core Hub enforces rule R8: rejects conflictDetection if the reverse pipeline does not exist."""

    def _make_fake_hub(self, initial_entities_by_pid):
        state_store = {pid: list(ents) for pid, ents in initial_entities_by_pid.items()}
        put_calls = []

        def fake_fetch(path, method='GET', token=None, body=None):
            parts = path.strip('/').split('/')
            if method == 'GET' and len(parts) == 3 and parts[0] == 'pipelines' and parts[2] == 'entities':
                pid = parts[1]
                if pid not in state_store:
                    raise _http_runtime_error(404, {'message': f'Pipeline {pid} not found'})
                return {'entities': state_store[pid]}
            if method == 'PUT' and len(parts) == 4 and parts[0] == 'pipelines' and parts[2] == 'config' and parts[3] == 'entities':
                pid = parts[1]
                entities = (body or {}).get('entities') or []
                # Enforce Core Hub R8: if any entity has active conflictDetection, a reverse pipeline must exist
                for ent in entities:
                    for ae in ent.get('agentEntities') or []:
                        et = ae.get('entityType') or {}
                        if et.get('type') == 'Target' and cd.is_active(et.get('conflictDetection')):
                            other_pids = [p for p in state_store if p != pid and state_store[p]]
                            if not other_pids:
                                raise _http_runtime_error(
                                    409,
                                    {
                                        'code': 'CONFLICT_PAIR_INVALID',
                                        'message': 'No reverse pipeline replicates target table back to source table',
                                        'findings': [{'rule': 'R8', 'severity': 'ERROR', 'message': 'Reverse pipeline missing'}],
                                    },
                                )
                put_calls.append((pid, entities))
                state_store[pid] = entities
                return {'status': 'ok'}
            raise AssertionError(f'Unexpected call: {method} {path}')

        return state_store, put_calls, fake_fetch

    def test_two_phase_auto_inferred_pair_succeeds_after_both_pipelines_exist(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "whitelist": ["ITEMS"],
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS",
                            "entityName": "items_ab",
                            "keys": ["ID"],
                            "customProperties": {"target": {"insertConflictStrategy": "SKIP", "conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                        }
                    },
                },
            }
        })
        yaml_ba = yaml.safe_dump({
            "SCH_B": {
                "target": "SCH_A",
                "tables": {
                    "whitelist": ["ITEMS"],
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS",
                            "entityName": "items_ba",
                            "keys": ["ID"],
                            "customProperties": {"target": {"insertConflictStrategy": "UPSERT", "conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                        }
                    },
                },
            }
        })
        # Phase 1 created both pipelines with conflictDetection deferred (NONE/absent)
        store, puts, fake_fetch = self._make_fake_hub({
            "new-ab": [_make_entity("new-e-ab", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS", insert_conflict_strategy="SKIP")],
            "new-ba": [_make_entity("new-e-ba", "items_ba", "SCH_B", "ITEMS", "SCH_A", "ITEMS", insert_conflict_strategy="UPSERT")],
        })
        sources = [
            ("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None),
            ("ba.yaml", "old-ba", {"pipelineId": "new-ba", "pipelineName": "B to A"}, yaml_ba, None),
        ]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=fake_fetch)
        self.assertEqual(warnings, [])
        self.assertEqual(len(notes), 2)
        self.assertEqual([p for p, _ in puts], ['new-ab', 'new-ba'])
        self.assertEqual(store["new-ab"][0]["agentEntities"][1]["entityType"]["conflictDetection"], {"mode": "BEFORE_IMAGE"})
        self.assertEqual(store["new-ba"][0]["agentEntities"][1]["entityType"]["conflictDetection"], {"mode": "BEFORE_IMAGE"})

    def test_two_phase_remaps_explicit_reverse_entity_ids_with_entity_prefix(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "whitelist": ["ITEMS"],
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS",
                            "entityName": "items_ab",
                            "customProperties": {
                                "target": {
                                    "conflictDetection": {
                                        "mode": "BEFORE_IMAGE",
                                        "reverseEntity": {
                                            "pipelineId": "old-ba",
                                            "entityId": "old-e-ba",
                                            "sameDataConfirmed": True,
                                            "entityName": "items_ba",
                                        },
                                    }
                                }
                            },
                        }
                    },
                },
            }
        })
        yaml_ba = yaml.safe_dump({
            "SCH_B": {
                "target": "SCH_A",
                "tables": {
                    "whitelist": ["ITEMS"],
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS",
                            "entityName": "items_ba",
                            "customProperties": {
                                "target": {
                                    "conflictDetection": {
                                        "mode": "BEFORE_IMAGE",
                                        "reverseEntity": {
                                            "pipelineId": "old-ab",
                                            "entityId": "old-e-ab",
                                            "sameDataConfirmed": True,
                                            "entityName": "items_ab",
                                        },
                                    }
                                }
                            },
                        }
                    },
                },
            }
        })
        remap = import_options.Remap(entity_prefix="qa_")
        store, _puts, fake_fetch = self._make_fake_hub({
            "new-ab": [_make_entity("new-e-ab", "qa_items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS")],
            "new-ba": [_make_entity("new-e-ba", "qa_items_ba", "SCH_B", "ITEMS", "SCH_A", "ITEMS")],
        })
        sources = [
            ("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, remap),
            ("ba.yaml", "old-ba", {"pipelineId": "new-ba", "pipelineName": "B to A"}, yaml_ba, remap),
        ]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=fake_fetch)
        self.assertEqual(warnings, [])
        self.assertEqual(len(notes), 2)
        cd_ab = store["new-ab"][0]["agentEntities"][1]["entityType"]["conflictDetection"]
        cd_ba = store["new-ba"][0]["agentEntities"][1]["entityType"]["conflictDetection"]
        self.assertEqual(cd_ab["reverseEntity"], {"pipelineId": "new-ba", "entityId": "new-e-ba", "sameDataConfirmed": True})
        self.assertEqual(cd_ba["reverseEntity"], {"pipelineId": "new-ab", "entityId": "new-e-ab", "sameDataConfirmed": True})

    def test_customize_partial_import_one_half_warns_instead_of_crashing(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {"custom": {"ITEMS": {"name": "items_ab", "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}}}}},
            }
        })
        _store, _puts, fake_fetch = self._make_fake_hub({
            "new-ab": [_make_entity("new-e-ab", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS")],
        })
        sources = [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None)]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=fake_fetch)
        self.assertEqual(notes, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("Reverse pipeline missing", warnings[0])

    def test_customize_partial_import_explicit_missing_reverse_pipeline_warns(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "custom": {
                        "ITEMS": {
                            "name": "items_ab",
                            "customProperties": {
                                "target": {
                                    "conflictDetection": {
                                        "mode": "BEFORE_IMAGE",
                                        "reverseEntity": {"pipelineId": "old-ba", "entityId": "old-e-ba", "entityName": "items_ba"},
                                    }
                                }
                            },
                        }
                    }
                },
            }
        })
        _store, puts, fake_fetch = self._make_fake_hub({
            "new-ab": [_make_entity("new-e-ab", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS")],
        })
        sources = [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None)]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=fake_fetch)
        self.assertEqual(notes, [])
        self.assertEqual(puts, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("old-ba", warnings[0])

    def test_no_http_calls_when_no_yaml_has_active_conflict_detection(self):
        yaml_plain = yaml.safe_dump({"SCH_A": {"target": "SCH_B", "tables": {"custom": {"ITEMS": {"keys": ["ID"]}}}}})
        called = []
        sources = [('plain.yaml', 'old-1', {'pipelineId': 'new-1', 'pipelineName': 'Plain'}, yaml_plain, None)]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=lambda *a, **k: called.append((a, k)))
        self.assertEqual(notes, [])
        self.assertEqual(warnings, [])
        self.assertEqual(called, [])

    def test_app_restore_conflict_detection_records_notes_and_warnings(self):
        job = app._ArchiveImport(contents=b'', agents_list=[], meta_by_old_id={}, udf_root=None)
        with patch.object(type(state), "token", new_callable=PropertyMock, return_value="tok"), patch.object(
            cd, "restore_for_pipelines", return_value=(["A to B: conflict detection restored on 1 entity(ies)"], ["B to A: warning"])
        ):
            app._restore_conflict_detection(job, [])
        self.assertEqual(job.notes, ["A to B: conflict detection restored on 1 entity(ies)"])
        self.assertEqual(job.warnings, ["B to A: warning"])

    def test_entity_import_options_defer_flag_default_and_enabled(self):
        self.assertIsNone(app._entity_import_options(frozenset()))
        opts = app._entity_import_options(frozenset(), defer_conflict_detection=True)
        self.assertIsNotNone(opts)
        self.assertTrue(opts.defer_conflict_detection)

    def test_multi_schema_yaml_layout_extracts_conflict_detection(self):
        config = {
            "schemas": {
                "SCH_A": {
                    "target": "SCH_B",
                    "tables": {
                        "custom": {
                            "ITEMS": {
                                "name": "items_ab",
                                "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                            }
                        }
                    },
                }
            }
        }
        entries = cd.extract_from_yaml(config)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["entity_name"], "items_ab")
        self.assertEqual(entries[0]["conflict_detection"], {"mode": "BEFORE_IMAGE"})

    def test_older_core_hub_400_on_phase_2_warns_cleanly(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {"custom": {"ITEMS": {"name": "items_ab", "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}}}}},
            }
        })
        def old_hub_fetch(path, method="GET", token=None, body=None):
            if method == "GET":
                return {"entities": [_make_entity("new-e-ab", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS")]}
            raise _http_runtime_error(400, {"message": "Unknown property conflictDetection"})
        sources = [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None)]
        notes, warnings = cd.restore_for_pipelines("tok", sources, fetch=old_hub_fetch)
        self.assertEqual(notes, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("Unknown property conflictDetection", warnings[0])




    def test_phase2_restore_unwraps_corehub_entity_envelope(self):
        """Real Core Hub GET /pipelines/{id}/entities wraps each item in {'entity': {...}}."""
        yaml_a = yaml.safe_dump({
            "s_a": {
                "target": "s_b",
                "tables": {
                    "whitelist": ["orders"],
                    "custom": {
                        "orders": {
                            "name": "orders",
                            "entityName": "orders_ab",
                            "customProperties": {
                                "target": {
                                    "conflictDetection": {"mode": "BEFORE_IMAGE"},
                                }
                            },
                        }
                    },
                },
            }
        })
        ent_a = {
            "entityId": "ent-new-a",
            "entityName": "orders_ab",
            "agentEntities": [
                {"entityType": {"type": "Source", "schemaName": "s_a", "tableName": "orders"}},
                {"entityType": {"type": "Target", "schemaName": "s_b", "tableName": "orders"}},
            ],
        }
        put_payloads = []

        def wrapped_fetch(path, method="GET", token=None, body=None):
            if method == "GET" and path == "/pipelines/new-a/entities":
                return [{"entity": ent_a, "status": "IDLE"}]
            if method == "PUT" and path == "/pipelines/new-a/config/entities":
                put_payloads.append(body)
                return {"ok": True}
            raise AssertionError(f"Unexpected call {method} {path}")

        notes, warnings = cd.restore_for_pipelines(
            "tok",
            [("a.yaml", "old-a", {"pipelineId": "new-a", "pipelineName": "a"}, yaml_a, None)],
            fetch=wrapped_fetch,
        )
        self.assertEqual(warnings, [])
        self.assertEqual(len(notes), 1)
        self.assertEqual(len(put_payloads), 1)
        saved_target = put_payloads[0]["entities"][0]["agentEntities"][1]["entityType"]
        self.assertEqual(saved_target["conflictDetection"], {"mode": "BEFORE_IMAGE"})

    def test_phase2_matches_real_export_entity_name_duplicate_tables_and_target_schema(self):
        """Real export writes name=target_table and entityName=entity_name, plus sourceTableName/targetSchema."""
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "whitelist": ["ITEMS", "ITEMS@@2"],
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS_TGT",
                            "entityName": "SCH_A.ITEMS_PRIMARY",
                            "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                        },
                        "ITEMS@@2": {
                            "name": "ITEMS_TGT",
                            "entityName": "SCH_A.ITEMS_SECONDARY",
                            "sourceTableName": "ITEMS",
                            "targetSchema": "SCH_B_ALT",
                            "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE", "granularity": "COLUMN"}}},
                        },
                    },
                },
            }
        })
        # Also include an unrelated entity whose entityName equals the target table name "ITEMS_TGT"
        # to prove Phase 2 matches entityName, NOT name.
        unrelated = _make_entity("e-unrelated", "ITEMS_TGT", "SCH_A", "OTHER", "SCH_B", "OTHER")
        primary = _make_entity("e-1", "PRE_SCH_A.ITEMS_PRIMARY", "SCH_A", "ITEMS", "SCH_B", "ITEMS_TGT")
        secondary = _make_entity("e-2", "PRE_SCH_A.ITEMS_SECONDARY", "SCH_A", "ITEMS", "SCH_B_ALT", "ITEMS_TGT")
        rev1 = _make_entity("e-rev-1", "SCH_B.ITEMS_REV", "SCH_B", "ITEMS_TGT", "SCH_A", "ITEMS")
        rev2 = _make_entity("e-rev-2", "SCH_B_ALT.ITEMS_REV", "SCH_B_ALT", "ITEMS_TGT", "SCH_A", "ITEMS")
        store, puts, fake_fetch = self._make_fake_hub({"new-ab": [unrelated, primary, secondary], "new-ba": [rev1, rev2]})
        remap = import_options.Remap(entity_prefix="PRE_")
        notes, warnings = cd.restore_for_pipelines(
            "tok",
            [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, remap)],
            fetch=fake_fetch,
        )
        self.assertEqual(warnings, [])
        self.assertEqual(len(notes), 1)
        self.assertEqual(len(puts), 1)
        saved_ids = [e["entityId"] for e in puts[0][1]]
        self.assertEqual(saved_ids, ["e-1", "e-2"])
        self.assertNotIn("conflictDetection", unrelated["agentEntities"][1]["entityType"])
        self.assertEqual(primary["agentEntities"][1]["entityType"]["conflictDetection"], {"mode": "BEFORE_IMAGE"})
        self.assertEqual(
            secondary["agentEntities"][1]["entityType"]["conflictDetection"],
            {"mode": "BEFORE_IMAGE", "granularity": "COLUMN"},
        )

    def test_phase2_warns_when_entity_not_found_instead_of_silent_drop(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "custom": {
                        "MISSING": {
                            "name": "MISSING",
                            "entityName": "SCH_A.MISSING_ENT",
                            "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                        }
                    }
                },
            }
        })
        _store, puts, fake_fetch = self._make_fake_hub({"new-ab": []})
        notes, warnings = cd.restore_for_pipelines(
            "tok",
            [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None)],
            fetch=fake_fetch,
        )
        self.assertEqual(puts, [])
        self.assertEqual(notes, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("SCH_A.MISSING_ENT", warnings[0])
        self.assertIn("not found", warnings[0])

    def test_phase2_get_entities_failure_is_not_cached_and_emits_warning(self):
        calls = {"n": 0}
        ent = _make_entity("e-1", "SCH_A.ITEMS", "SCH_A", "ITEMS", "SCH_B", "ITEMS")

        def flaky_fetch(path, method="GET", token=None, body=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient 503")
            return [ent]

        ctx = cd._RestoreContext(token="tok", fetch_fn=flaky_fetch)
        ents1, err1 = ctx.get_entities("p-1")
        self.assertIsNone(ents1)
        self.assertIn("transient 503", err1)
        self.assertNotIn("p-1", ctx.entities_cache)

        ents2, err2 = ctx.get_entities("p-1")
        self.assertIsNone(err2)
        self.assertEqual(len(ents2), 1)

    def test_phase2_respects_skipped_existing_entities(self):
        yaml_ab = yaml.safe_dump({
            "SCH_A": {
                "target": "SCH_B",
                "tables": {
                    "custom": {
                        "ITEMS": {
                            "name": "ITEMS",
                            "entityName": "items_ab",
                            "customProperties": {"target": {"conflictDetection": {"mode": "BEFORE_IMAGE"}}},
                        }
                    }
                },
            }
        })
        store, puts, fake_fetch = self._make_fake_hub({
            "new-ab": [_make_entity("e-1", "items_ab", "SCH_A", "ITEMS", "SCH_B", "ITEMS")],
        })
        notes, warnings = cd.restore_for_pipelines(
            "tok",
            [("ab.yaml", "old-ab", {"pipelineId": "new-ab", "pipelineName": "A to B"}, yaml_ab, None)],
            fetch=fake_fetch,
            skipped_entities_by_pid={"new-ab": {"items_ab"}},
        )
        self.assertEqual(warnings, [])
        self.assertEqual(puts, [])
        self.assertTrue(any("skipped" in n for n in notes))
        self.assertNotIn("conflictDetection", store["new-ab"][0]["agentEntities"][1]["entityType"])

    def test_export_reverse_lookup_failure_is_not_cached_and_warns(self):
        calls = {"n": 0}
        warnings = []

        def flaky_fetch(path, method="GET", token=None, body=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return [{"entityId": "e-ba", "entityName": "items_ba"}]

        resolver = cd.make_reverse_entity_name_resolver("tok", fetch=flaky_fetch, warnings=warnings)
        with patch.object(cd.logger, "warning") as warn_mock:
            self.assertIsNone(resolver("p-ba", "e-ba"))
        self.assertTrue(warn_mock.called)
        self.assertEqual(len(warnings), 1)
        # Subsequent call retries and succeeds because failure was not cached
        self.assertEqual(resolver("p-ba", "e-ba"), "items_ba")

    def test_app_effective_remap_merges_env_and_plan_remap(self):
        import automator_app.app as automator_app
        env_remap = import_options.Remap(entity_prefix="ENV_", schemas={"A": "A_ENV"})
        plan_remap = import_options.Remap(schemas={"A": "A_PLAN"})
        env_opts = import_options.ImportOptions(remap=env_remap)
        with patch.object(import_options, "from_env_if_requested", return_value=env_opts):
            merged = automator_app._effective_remap({"remap": plan_remap})
            self.assertEqual(merged.entity_prefix, "ENV_")
            self.assertEqual(merged.schema("A"), "A_PLAN")
            env_only = automator_app._effective_remap(None)
            self.assertEqual(env_only.entity_prefix, "ENV_")

    def test_app_restore_conflict_detection_exception_becomes_warning(self):
        import automator_app.app as automator_app
        job = automator_app._ArchiveImport(contents=b"", agents_list=[], meta_by_old_id={}, udf_root=None)
        with patch.object(cd, "restore_for_pipelines", side_effect=RuntimeError("unexpected crash")):
            automator_app._restore_conflict_detection(job, [])
        self.assertTrue(any("unexpected crash" in w for w in job.warnings))


if __name__ == "__main__":
    unittest.main()
