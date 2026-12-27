"""Execution ownership, source provenance, and factual progress validation."""


def validate_executions(rows, source, get, require):
    result_sources = {}
    for row in rows["executions"]:
        require(row["visibility"] == "foreground" or row["contract_snapshot"] is not None,
                "background execution lacks its explicit declaration")
        if row["invocation_id"] is not None:
            invocation = get("activity_invocations", row["invocation_id"])
            require((row["agent_id"], row["scope_kind"], row["scope_team_id"], row["runtime_generation"]) ==
                    (invocation["agent_id"], invocation["scope_kind"], invocation["scope_team_id"], invocation["runtime_generation"]), "execution captured scope mismatch")
        else:
            require(type(row["metadata"]) is dict and row["metadata"].get("origin") == "host"
                    and row["call_id"] is not None and row["contract_snapshot"] is not None, "Host execution lacks admission provenance")
        if row["contract_snapshot"] is not None:
            import json
            from ai_team_team.core.activity.contracts import ToolExecutionContract
            contract = dict(row["contract_snapshot"])
            executor = contract.pop("executor", None)
            storage = contract.pop("result_storage", None)
            require(type(executor) is str and bool(executor.strip()), "execution executor binding snapshot missing")
            require(storage in {"protected", "transient"}, "execution result-storage policy missing")
            try:
                declared = ToolExecutionContract.model_validate_json(json.dumps(contract))
            except (TypeError, ValueError):
                require(False, "invalid execution contract snapshot")
            require(tuple(row["effects"]) == declared.effects, "execution effects disagree with captured contract")
            require(row["visibility"] == "foreground" or declared.background_allowed, "execution cannot become background without permission")
            require(declared.required_scope != "agent_team" or row["scope_kind"] == "agent_team",
                    "execution lacks the AgentTeam scope required by its contract")
            require(type(row["metadata"]) is dict and set(row["metadata"]) == {"description", "labels", "origin"}
                    and type(row["metadata"]["description"]) is str
                    and type(row["metadata"]["labels"]) is list and all(type(label) is str for label in row["metadata"]["labels"])
                    and row["metadata"]["origin"] == ("model" if row["invocation_id"] else "host"), "invalid execution metadata")
            require(type(row["source_references"]) is list, "missing execution source provenance")
            for provenance in row["source_references"]:
                require(type(provenance) is dict and type(provenance.get("kind")) is str and provenance["kind"] in {
                    "library", "archive_library", "external", "public_library", "health_incident", "execution_result",
                }, "invalid execution source provenance")
                if provenance["kind"] in {"library", "archive_library"}:
                    require(set(provenance) == {"kind", "lib_id", "path", "scope_team_id"}, "invalid library source provenance fields")
                    library = source("libraries", provenance["lib_id"])
                    require(provenance["scope_team_id"] == row["scope_team_id"], "execution source scope changed")
                    if library["library_kind"] == "agent_private":
                        require(library["owner_agent_id"] == row["agent_id"], "execution source private owner mismatch")
                    if provenance["kind"] == "archive_library":
                        require(library["library_kind"] == "team" and library["lifecycle_state"] == "archived"
                                and any(interval["team_id"] == library["owner_team_id"]
                                        and interval["agent_id"] == row["agent_id"]
                                        and interval["leave_event_id"] is not None
                                        and (archive := get("chat_events", interval["leave_event_id"])["doclib_archive"]) is not None
                                        and archive["member_access"] and library["lib_id"] in archive["directories"]
                                        for interval in rows["membership_intervals"]), "execution lacks a personal archive grant")
                    from ai_team_team.doc_library import DocumentLibrary
                    try:
                        normalized = DocumentLibrary._normalize_path(provenance["path"] or "/", allow_root=True)
                    except (TypeError, ValueError, PermissionError):
                        require(False, "invalid execution source path")
                    require(normalized == provenance["path"], "execution source path is not canonical")
                elif provenance["kind"] == "public_library":
                    require(set(provenance) == {"kind", "lib_id"} and row["tool_name"] == "list_public_libraries",
                            "invalid public library source provenance")
                    require(source("libraries", provenance["lib_id"])["library_kind"] == "team",
                            "public library source cannot refer to a private library")
                elif provenance["kind"] == "health_incident":
                    require(set(provenance) == {"kind", "incident_id"} and row["tool_name"] in {"list_health_incidents", "inspect_health_incident"},
                            "invalid health incident source provenance")
                    get("health_incidents", provenance["incident_id"])
                elif provenance["kind"] == "execution_result":
                    require(set(provenance) == {"kind", "execution_id"} and type(provenance["execution_id"]) is str
                            and len(row["source_references"]) == 1 and row["tool_name"] == "read_background_task_result",
                            "invalid execution result source provenance")
                    original = get("executions", provenance["execution_id"])
                    require(original["agent_id"] == row["agent_id"], "execution result source owner mismatch")
                    payload = get("execution_payloads", f"INPUT-{row['execution_id']}")["content"]
                    arguments = payload.get("arguments") if type(payload) is dict else None
                    require(type(arguments) is dict and type(arguments.get("args")) is list
                            and type(arguments.get("kwargs")) is dict, "execution result source lacks bound input")
                    args, kwargs = arguments["args"], arguments["kwargs"]
                    require((args[0] if args else kwargs.get("execution_id")) == original["execution_id"],
                            "execution result source differs from its bound input")
                    result_sources[row["execution_id"]] = original["execution_id"]
            require(any(payload["execution_id"] == row["execution_id"] and payload["content_kind"] == "input"
                        for payload in rows["execution_payloads"]), "execution lacks its committed input reference")
            attempts = [item for item in rows["execution_attempts"] if item["execution_id"] == row["execution_id"]]
            require(sorted(item["attempt_index"] for item in attempts) == list(range(1, len(attempts) + 1)),
                    "execution attempt ordering is incomplete")
            require(bool(attempts) == (row["started_at"] is not None), "execution start and dispatch evidence disagree")
            require(row["status"] != "completed" or bool(attempts), "completed execution was never dispatched")
            if row["status"] in {"completed", "failed", "cancelled"}:
                require(row["finished_at"] is not None, "terminal execution lacks its completion timing")
            if row["status"] in {"completed", "failed"}:
                require(any(payload["execution_id"] == row["execution_id"] and payload["content_kind"] == "result"
                            for payload in rows["execution_payloads"]), "terminal execution lacks its confirmed result envelope")
            observations = [item for item in rows["execution_observations"] if item["execution_id"] == row["execution_id"]]
            require(all(type(item["observation_index"]) is int for item in observations), "execution health ordering is missing")
            require(sorted(item["observation_index"] for item in observations) == list(range(1, len(observations) + 1)),
                    "execution health ordering is incomplete")
        require(row["started_at"] is None or row["started_at"] >= row["created_at"], "execution started before admission")
        require(row["finished_at"] is None or row["status"] in {"completed", "failed", "cancelled"}
                and row["finished_at"] >= (row["started_at"] if row["started_at"] is not None else row["created_at"]), "invalid execution completion timing")
        require(type(row["effects"]) is list and bool(row["effects"])
                and all(type(effect) is str and effect in {"read_only", "artifact_write", "domain_mutation", "self_modification", "undeclared"} for effect in row["effects"])
                and len(set(row["effects"])) == len(row["effects"]), "execution effects snapshot invalid")
    checked = set()
    for execution_id in result_sources:
        chain = set()
        while execution_id in result_sources and execution_id not in checked:
            require(execution_id not in chain, "execution result source cycle")
            chain.add(execution_id)
            execution_id = result_sources[execution_id]
        checked.update(chain)
    for row in rows["execution_payloads"]:
        require(get("executions", row["execution_id"])["agent_id"] == row["agent_id"], "payload owner mismatch")
        if get("executions", row["execution_id"])["contract_snapshot"] is not None:
            import hashlib
            import json
            actual_digest = hashlib.sha256(json.dumps(row["content"], sort_keys=True, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            require(row["digest"] == actual_digest, "execution payload digest mismatch")
            expected_id = ("INPUT-" if row["content_kind"] == "input" else "RESULT-") + row["execution_id"]
            require(row["payload_id"] == expected_id, "execution payload reference is not canonical")
            content = row["content"]
            require(type(content) is dict, "execution payload must be an object")
            if row["content_kind"] == "result":
                from ai_team_team.core.response import ToolResultStatus
                fields = {"status", "content", "error_kind", "attempts", "transient"}
                require(set(content) in (fields, fields | {"directory_source_indices"}), "invalid result envelope")
                require(content["status"] in {item.value for item in ToolResultStatus}
                        and (content["error_kind"] is None or type(content["error_kind"]) is str), "invalid result classification")
                require(get("executions", row["execution_id"])["status"] == ("completed" if content["status"] == "success" else "failed"),
                        "result classification disagrees with the terminal execution")
                execution = get("executions", row["execution_id"])
                if "directory_source_indices" in content:
                    indices = content["directory_source_indices"]
                    sources = execution["source_references"]
                    expected_kind = {"list_library_files": "library",
                                     "list_archived_library_files": "archive_library"}.get(execution["tool_name"])
                    require(content["status"] == "success" and expected_kind is not None
                            and type(indices) is list and bool(indices)
                            and all(type(index) is int and 0 <= index < len(sources) for index in indices)
                            and indices[0] == 0 and indices == sorted(set(indices))
                            and all(sources[index]["kind"] == expected_kind for index in indices),
                            "directory result provenance must select its directory and admitted sources")
                transient = execution["visibility"] == "foreground" and execution["contract_snapshot"]["result_storage"] == "transient"
                require(type(content["transient"]) is bool and content["transient"] == transient, "result storage policy mismatch")
                require(content["content"] is None if content["transient"] else type(content["content"]) is str,
                        "transient result body was persisted")
                require(type(content["attempts"]) is int and content["attempts"] >= 1, "invalid result attempt count")
            else:
                require(set(content) == {"arguments", "transient"} and type(content["transient"]) is bool,
                        "invalid execution input envelope")
                arguments = content["arguments"]
                if content["transient"]:
                    original = result_sources.get(row["execution_id"])
                    reference = {"args": [], "kwargs": {"execution_id": original}} if original is not None else {}
                    require(arguments == reference, "transient execution input contains more than its required source identity")
                else:
                    require(type(arguments) is dict and set(arguments) == {"args", "kwargs"}
                            and type(arguments["args"]) is list and type(arguments["kwargs"]) is dict,
                            "invalid execution arguments")
    for row in rows["execution_observations"]:
        if row["attempt_id"]:
            require(get("execution_attempts", row["attempt_id"])["execution_id"] == row["execution_id"], "observation attempt mismatch")
    for row in rows["execution_controls"]:
        require(get("executions", row["execution_id"])["agent_id"] == row["requester_agent_id"], "control requester mismatch")
        require((row["acknowledgement"] == "acknowledged") == (row["acknowledged_at"] is not None), "control acknowledgement evidence mismatch")
