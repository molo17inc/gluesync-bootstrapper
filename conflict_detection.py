# This program is part of Gluesync.
#
# Bootstrapper is dual-licensed under the following licenses:
#
# 1. GNU General Public License (GPL) Version 3
#    You may use, modify, and distribute this software under the terms of the GPL v3.
#    See the LICENSE-GPL file or <http://www.gnu.org/licenses/gpl-3.0.html> for details.
#    This option is available at no cost, but any derivative works must also be licensed
#    under GPL v3.
#
# 2. MOLO17 Commercial License
#    Alternatively, you may use this software under the MOLO17 Commercial License,
#    which includes a warranty and permits proprietary use. Contact MOLO17 at info@molo17.com
#    for licensing terms and conditions.
#
# You must choose one of these licenses to use this software. Using this software implies
# acceptance of one of these licenses. See the accompanying LICENSE files or contact
# MOLO17 for more information.
#
# Copyright (C) 2025 MOLO17. All rights reserved.

"""Export and two-phase restore of entity-level conflictDetection (Core Hub 2.3.4+).

Core Hub stores conflictDetection on the target entityType alongside insertConflictStrategy.
Default mode == "NONE" is omitted on both export and import so Core Hub versions older than 2.3.4
and non-bidirectional pipelines remain byte-for-byte compatible.

During a multi-pipeline backup restore, Core Hub refuses to save an entity with active
conflictDetection while its reverse pipeline does not exist yet (rule R8). Restores therefore
run in two phases:

1. Phase 1 creates every pipeline and its entities with conflictDetection deferred.
2. Phase 2 applies conflictDetection onto the restored entities via
   PUT /pipelines/{pipelineId}/config/entities once every pipeline of the backup exists,
   remapping explicit reverseEntity pipeline/entity IDs when present.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import yaml

from commons import fetch_core_hub

logger = logging.getLogger(__name__)

KEY = "conflictDetection"
STRATEGY_KEY = "insertConflictStrategy"
MODE_NONE = "NONE"
DEFAULT_GRANULARITY = "ROW"
DEFAULT_RATE_THRESHOLD = 20
_DEFAULT_STRATEGIES = frozenset({"DEFAULT", "UPSERT"})

Fetch = Callable[..., Any]
ReverseNameResolver = Callable[[str, str], Optional[str]]


def is_active(value: Any) -> bool:
    """Whether value is a non-default conflictDetection mapping (mode != NONE)."""
    if not isinstance(value, dict):
        return False
    mode = value.get("mode")
    if not isinstance(mode, str) or not mode.strip():
        return False
    return mode.strip().upper() != MODE_NONE


def _normalize_reverse_for_export(
    rev: Any,
    resolve_reverse_name: Optional[ReverseNameResolver] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(rev, dict):
        return None
    pipeline_id = rev.get("pipelineId")
    entity_id = rev.get("entityId")
    if not pipeline_id or not entity_id:
        return None
    pid_str, eid_str = str(pipeline_id), str(entity_id)
    out: Dict[str, Any] = {"pipelineId": pid_str, "entityId": eid_str}
    if rev.get("sameDataConfirmed") is True:
        out["sameDataConfirmed"] = True
    entity_name = rev.get("entityName")
    if not entity_name and resolve_reverse_name is not None:
        entity_name = resolve_reverse_name(pid_str, eid_str)
    if isinstance(entity_name, str) and entity_name.strip():
        out["entityName"] = entity_name.strip()
    return out


def _clean_column_groups(groups: Any) -> List[List[str]]:
    if not isinstance(groups, list):
        return []
    return [
        [str(col) for col in group if col is not None]
        for group in groups
        if isinstance(group, list) and group
    ]


def normalize_for_export(
    value: Any,
    *,
    resolve_reverse_name: Optional[ReverseNameResolver] = None,
) -> Optional[Dict[str, Any]]:
    """Compact YAML representation of an active conflictDetection, or None when default."""
    if not is_active(value):
        return None
    out: Dict[str, Any] = {"mode": str(value["mode"]).strip()}

    owned = value.get("gluesyncOwnedColumns")
    if isinstance(owned, list) and owned:
        out["gluesyncOwnedColumns"] = [str(c) for c in owned if c is not None]

    granularity = value.get("granularity")
    if (
        isinstance(granularity, str)
        and granularity.strip()
        and granularity.strip().upper() != DEFAULT_GRANULARITY
    ):
        out["granularity"] = granularity.strip()

    cleaned_groups = _clean_column_groups(value.get("columnGroups"))
    if cleaned_groups:
        out["columnGroups"] = cleaned_groups

    threshold = value.get("conflictRateThresholdPercent")
    if (
        isinstance(threshold, int)
        and not isinstance(threshold, bool)
        and threshold != DEFAULT_RATE_THRESHOLD
    ):
        out["conflictRateThresholdPercent"] = threshold

    rev = _normalize_reverse_for_export(value.get("reverseEntity"), resolve_reverse_name)
    if rev is not None:
        out["reverseEntity"] = rev
    return out


def lift_for_export(
    target_cp: Dict[str, Any],
    target_et: Dict[str, Any],
    *,
    resolve_reverse_name: Optional[ReverseNameResolver] = None,
) -> None:
    """Lift active conflictDetection (and non-default strategy when active) into target_cp."""
    raw = target_et.get(KEY)
    if not is_active(raw):
        raw = target_cp.get(KEY)

    normalized = normalize_for_export(raw, resolve_reverse_name=resolve_reverse_name)
    if normalized is None:
        target_cp.pop(KEY, None)
        return

    target_cp[KEY] = normalized

    # Preserve non-default site-priority strategy (e.g. SKIP / FAIL) configured via UI
    # when agentEntity.customProperties was empty.
    if STRATEGY_KEY not in target_cp:
        strategy = target_et.get(STRATEGY_KEY)
        if (
            isinstance(strategy, str)
            and strategy.strip()
            and strategy.strip().upper() not in _DEFAULT_STRATEGIES
        ):
            target_cp[STRATEGY_KEY] = strategy.strip()


def normalize_for_hub(value: Any) -> Optional[Dict[str, Any]]:
    """Core Hub ConflictDetection payload dict, or None when absent/default (pre-2.3.4 safe)."""
    if not is_active(value):
        return None
    out: Dict[str, Any] = {"mode": str(value["mode"]).strip()}

    owned = value.get("gluesyncOwnedColumns")
    if isinstance(owned, list) and owned:
        out["gluesyncOwnedColumns"] = [str(c) for c in owned if c is not None]

    granularity = value.get("granularity")
    if isinstance(granularity, str) and granularity.strip():
        out["granularity"] = granularity.strip()

    cleaned_groups = _clean_column_groups(value.get("columnGroups"))
    if cleaned_groups:
        out["columnGroups"] = cleaned_groups

    threshold = value.get("conflictRateThresholdPercent")
    if isinstance(threshold, int) and not isinstance(threshold, bool):
        out["conflictRateThresholdPercent"] = threshold

    rev = value.get("reverseEntity")
    if isinstance(rev, dict) and rev.get("pipelineId") and rev.get("entityId"):
        out["reverseEntity"] = {
            "pipelineId": str(rev["pipelineId"]),
            "entityId": str(rev["entityId"]),
            "sameDataConfirmed": bool(rev.get("sameDataConfirmed", False)),
        }
    return out


def _unwrap_entities(response: Any) -> List[Dict[str, Any]]:
    raw_items: List[Any] = []
    if isinstance(response, list):
        raw_items = response
    elif isinstance(response, dict) and isinstance(response.get("entities"), list):
        raw_items = response["entities"]
    unwrapped: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        inner = item.get("entity")
        unwrapped.append(inner if isinstance(inner, dict) else item)
    return unwrapped


def make_reverse_entity_name_resolver(
    token: str,
    fetch: Optional[Fetch] = None,
) -> ReverseNameResolver:
    """Lazy, per-pipeline cached lookup of entityName by (pipelineId, entityId)."""
    fetch_fn = fetch or fetch_core_hub
    cache: Dict[str, Dict[str, str]] = {}

    def _resolve(pipeline_id: str, entity_id: str) -> Optional[str]:
        if pipeline_id not in cache:
            try:
                raw = fetch_fn(f"/pipelines/{pipeline_id}/entities", token=token)
                entities = _unwrap_entities(raw)
                cache[pipeline_id] = {
                    str(e["entityId"]): str(e["entityName"])
                    for e in entities
                    if e.get("entityId") and e.get("entityName")
                }
            except Exception as exc:  # pylint: disable=broad-except
                logger.debug(
                    "Could not resolve reverse entity name in pipeline %s: %s",
                    pipeline_id,
                    exc,
                )
                cache[pipeline_id] = {}
        return cache[pipeline_id].get(entity_id)

    return _resolve


def _iter_yaml_schemas(config: Any) -> List[Tuple[str, Dict[str, Any]]]:
    if not isinstance(config, dict):
        return []
    nested = config.get("schemas")
    root = nested if isinstance(nested, dict) else config
    return [
        (str(k), v)
        for k, v in root.items()
        if isinstance(v, dict) and isinstance(v.get("tables"), dict)
    ]


def _apply_remap_name(remap: Any, entity_name: Optional[str]) -> Optional[str]:
    if not entity_name:
        return None
    if remap is not None and hasattr(remap, "entity_name"):
        return remap.entity_name(entity_name)
    return entity_name


def _build_entry(
    schema_pair: Tuple[str, str],
    table_key: str,
    table_cfg: Dict[str, Any],
    raw_cd: Dict[str, Any],
    remap: Any,
) -> Dict[str, Any]:
    src_schema, tgt_schema = schema_pair
    src_table = str(table_cfg.get("sourceTable") or table_key)
    tgt_table = str(table_cfg.get("targetTable") or src_table)
    raw_name = table_cfg.get("name")
    if remap is not None:
        return {
            "table_key": str(table_key),
            "entity_name": _apply_remap_name(remap, str(raw_name)) if raw_name else None,
            "source_schema": remap.schema(src_schema),
            "target_schema": remap.target_schema(tgt_schema),
            "source_table": remap.table(src_schema, src_table),
            "target_table": remap.target_table(tgt_schema, tgt_table),
            "conflict_detection": raw_cd,
        }
    return {
        "table_key": str(table_key),
        "entity_name": str(raw_name) if raw_name else None,
        "source_schema": src_schema,
        "target_schema": tgt_schema,
        "source_table": src_table,
        "target_table": tgt_table,
        "conflict_detection": raw_cd,
    }


def _table_conflict_detection(table_cfg: Dict[str, Any], schema_target_cp: Dict[str, Any]) -> Any:
    """Return the table-level conflictDetection, falling back to the schema-level one."""
    table_target_cp = (table_cfg.get("customProperties") or {}).get("target") or {}
    if KEY in table_target_cp:
        return table_target_cp.get(KEY)
    return schema_target_cp.get(KEY)


def _entries_for_schema(
    src_schema: str,
    schema_cfg: Dict[str, Any],
    remap: Any,
) -> List[Dict[str, Any]]:
    """Return the active-conflictDetection entries of one YAML schema block."""
    custom_tables = (schema_cfg.get("tables") or {}).get("custom") or {}
    if not isinstance(custom_tables, dict):
        return []
    tgt_schema = str(schema_cfg.get("target") or src_schema)
    schema_target_cp = (schema_cfg.get("customProperties") or {}).get("target") or {}
    entries: List[Dict[str, Any]] = []
    for table_key, table_cfg in custom_tables.items():
        if not isinstance(table_cfg, dict):
            continue
        raw_cd = _table_conflict_detection(table_cfg, schema_target_cp)
        if is_active(raw_cd):
            entries.append(
                _build_entry((src_schema, tgt_schema), str(table_key), table_cfg, raw_cd, remap)
            )
    return entries


def extract_from_yaml(config: Any, remap: Any = None) -> List[Dict[str, Any]]:
    """Return every table entry in config that declares an active conflictDetection."""
    entries: List[Dict[str, Any]] = []
    for src_schema, schema_cfg in _iter_yaml_schemas(config):
        entries.extend(_entries_for_schema(src_schema, schema_cfg, remap))
    return entries


def _agent_entity_by_type(entity: Dict[str, Any], role: str) -> Optional[Dict[str, Any]]:
    for ae in entity.get("agentEntities") or []:
        if isinstance(ae, dict) and (ae.get("entityType") or {}).get("type") == role:
            return ae
    return None


def _ae_location(ae: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    if not isinstance(ae, dict):
        return "", ""
    table = ae.get("table") or {}
    eobj = ae.get("entityObject") or {}
    schema = str(table.get("schema") or eobj.get("scope") or "")
    name = str(table.get("name") or eobj.get("collection") or "")
    return schema.casefold(), name.casefold()


def _match_by_name(wanted_name: str, entities: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for ent in entities:
        if ent.get("entityName") == wanted_name:
            return ent
    folded = wanted_name.casefold()
    for ent in entities:
        if str(ent.get("entityName") or "").casefold() == folded:
            return ent
    return None


def _match_entity(
    entry: Dict[str, Any],
    entities: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    wanted_name = entry.get("entity_name")
    if wanted_name:
        matched = _match_by_name(wanted_name, entities)
        if matched is not None:
            return matched

    wanted_tgt = (str(entry["target_schema"]).casefold(), str(entry["target_table"]).casefold())
    wanted_src = (str(entry["source_schema"]).casefold(), str(entry["source_table"]).casefold())
    for ent in entities:
        tgt_loc = _ae_location(_agent_entity_by_type(ent, "Target"))
        src_loc = _ae_location(_agent_entity_by_type(ent, "Source"))
        if tgt_loc == wanted_tgt and src_loc == wanted_src:
            return ent
    for ent in entities:
        if _ae_location(_agent_entity_by_type(ent, "Target")) == wanted_tgt:
            return ent
    return None


def _error_payload(exc: BaseException) -> Optional[Dict[str, Any]]:
    """Return the JSON object body of the HTTP response attached to exc, if any."""
    response = getattr(exc.__cause__, "response", None) or getattr(exc, "response", None)
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _finding_messages(findings: Any) -> List[str]:
    """Return the non-empty message of each finding dict in a Core Hub findings list."""
    if not isinstance(findings, list):
        return []
    return [
        str(f.get("message"))
        for f in findings
        if isinstance(f, dict) and f.get("message")
    ]


def _error_detail(exc: BaseException) -> str:
    payload = _error_payload(exc)
    if payload is None:
        return str(exc)
    msg = payload.get("message") or payload.get("error")
    f_msgs = _finding_messages(payload.get("findings"))
    if f_msgs:
        joined = "; ".join(f_msgs)
        return f"{msg}: {joined}" if msg else joined
    if msg:
        return str(msg)
    return str(exc)


@dataclass
class _RestoreContext:
    token: str
    fetch_fn: Fetch
    pipeline_id_map: Dict[str, str] = field(default_factory=dict)
    remaps_by_new_pid: Dict[str, Any] = field(default_factory=dict)
    entities_cache: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    def get_entities(self, pid: str) -> List[Dict[str, Any]]:
        """Return cached entity list for pipeline pid."""
        if pid not in self.entities_cache:
            try:
                raw = self.fetch_fn(f"/pipelines/{pid}/entities", token=self.token)
                self.entities_cache[pid] = _unwrap_entities(raw)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning(
                    "Failed to list entities of pipeline %s for conflictDetection restore: %s",
                    pid,
                    exc,
                )
                self.entities_cache[pid] = []
        return self.entities_cache[pid]


def _find_reverse_entity_id(
    rev_entities: List[Dict[str, Any]],
    old_rev_eid: str,
    rev_name: Any,
    rev_remap: Any,
) -> Optional[str]:
    if any(str(e.get("entityId")) == old_rev_eid for e in rev_entities):
        return old_rev_eid
    if not isinstance(rev_name, str) or not rev_name.strip():
        return None
    base_name = rev_name.strip()
    candidates = {base_name.casefold()}
    remapped = _apply_remap_name(rev_remap, base_name)
    if remapped:
        candidates.add(remapped.casefold())
    for ent in rev_entities:
        if str(ent.get("entityName") or "").casefold() in candidates and ent.get("entityId"):
            return str(ent["entityId"])
    return None


def _remap_reverse_entity(
    ctx: _RestoreContext,
    rev: Dict[str, Any],
    entity_label: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    old_rev_pid = str(rev.get("pipelineId") or "")
    old_rev_eid = str(rev.get("entityId") or "")
    rev_name = rev.get("entityName")

    new_rev_pid = ctx.pipeline_id_map.get(old_rev_pid)
    if new_rev_pid is None:
        if not (old_rev_pid and ctx.get_entities(old_rev_pid)):
            return None, (
                f"conflictDetection not applied on {entity_label}: "
                f"reverse pipeline '{old_rev_pid}' was not imported and was not found on Core Hub"
            )
        new_rev_pid = old_rev_pid

    new_rev_eid = _find_reverse_entity_id(
        ctx.get_entities(new_rev_pid),
        old_rev_eid,
        rev_name,
        ctx.remaps_by_new_pid.get(new_rev_pid),
    )
    if not new_rev_eid:
        return None, (
            f"conflictDetection not applied on {entity_label}: "
            f"reverse entity '{rev_name or old_rev_eid}' not found in pipeline '{new_rev_pid}'"
        )

    return {
        "pipelineId": new_rev_pid,
        "entityId": new_rev_eid,
        "sameDataConfirmed": bool(rev.get("sameDataConfirmed", False)),
    }, None


def _prepare_entity_update(
    ctx: _RestoreContext,
    entry: Dict[str, Any],
    entities: List[Dict[str, Any]],
    label: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    entity = _match_entity(entry, entities)
    entity_label = entry.get("entity_name") or entry.get("table_key") or "unknown"
    if entity is None:
        return None, None
    target_ae = _agent_entity_by_type(entity, "Target")
    if target_ae is None:
        return None, (
            f"{label}: entity '{entity_label}' has no Target agentEntity; conflictDetection skipped"
        )

    cd_payload = normalize_for_hub(entry["conflict_detection"])
    if cd_payload is None:
        return None, None

    raw_rev = entry["conflict_detection"].get("reverseEntity")
    if isinstance(raw_rev, dict) and raw_rev.get("pipelineId") and raw_rev.get("entityId"):
        remapped_rev, warn = _remap_reverse_entity(ctx, raw_rev, f"{label}/{entity_label}")
        if warn:
            return None, warn
        cd_payload["reverseEntity"] = remapped_rev

    target_et = target_ae.setdefault("entityType", {})
    target_et[KEY] = cd_payload
    return entity, None


def _collect_pipeline_updates(
    ctx: _RestoreContext,
    new_pid: str,
    label: str,
    entries: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    entities = ctx.get_entities(new_pid)
    to_save: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seen_ids: set = set()
    for entry in entries:
        updated, warn = _prepare_entity_update(ctx, entry, entities, label)
        if warn:
            warnings.append(warn)
        if updated is not None:
            eid = str(updated.get("entityId") or id(updated))
            if eid not in seen_ids:
                seen_ids.add(eid)
                to_save.append(updated)
    return to_save, warnings


def _parse_sources(
    ctx: _RestoreContext,
    sources: List[Tuple[str, Optional[str], Dict[str, Any], str, Any]],
) -> List[Tuple[str, str, List[Dict[str, Any]]]]:
    parsed: List[Tuple[str, str, List[Dict[str, Any]]]] = []
    for name, old_pid, created, yaml_text, remap in sources:
        new_pid = str(created.get("pipelineId") or "")
        if not new_pid:
            continue
        if old_pid is not None:
            ctx.pipeline_id_map[str(old_pid)] = new_pid
        ctx.remaps_by_new_pid[new_pid] = remap
        try:
            config = yaml.safe_load(yaml_text)
        except yaml.YAMLError:
            continue
        entries = extract_from_yaml(config, remap=remap)
        if entries:
            parsed.append((str(created.get("pipelineName") or name), new_pid, entries))
    return parsed


def restore_for_pipelines(
    token: str,
    sources: List[Tuple[str, Optional[str], Dict[str, Any], str, Any]],
    fetch: Optional[Fetch] = None,
) -> Tuple[List[str], List[str]]:
    """Phase 2 restore: apply deferred conflictDetection after every pipeline exists.

    sources items are (member_name, old_pipeline_id, created_pipeline_dict, yaml_text, remap).
    Returns (notes, warnings). Makes zero HTTP calls when no pipeline YAML declares active
    conflictDetection.
    """
    ctx = _RestoreContext(token=token, fetch_fn=fetch or fetch_core_hub)
    parsed = _parse_sources(ctx, sources)
    if not parsed:
        return [], []

    notes: List[str] = []
    warnings: List[str] = []
    for label, new_pid, entries in parsed:
        to_save, item_warnings = _collect_pipeline_updates(ctx, new_pid, label, entries)
        warnings.extend(item_warnings)
        if not to_save:
            continue
        try:
            ctx.fetch_fn(
                f"/pipelines/{new_pid}/config/entities",
                method="PUT",
                token=ctx.token,
                body={"entities": to_save},
            )
            notes.append(f"{label}: conflict detection restored on {len(to_save)} entity(ies)")
        except Exception as exc:  # pylint: disable=broad-except
            detail = _error_detail(exc)
            logger.warning(
                "Failed to restore conflictDetection on pipeline %s (%s): %s",
                label,
                new_pid,
                detail,
            )
            warnings.append(f"{label}: could not restore conflictDetection: {detail}")

    return notes, warnings
