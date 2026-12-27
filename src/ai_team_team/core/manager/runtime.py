"""Model, tool, preset, token-counter, and capability registries."""

import asyncio
import inspect
import os
from collections.abc import Mapping
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
    Union,
)

from ai_team_team.gated_reader import (
    TokenCountResult,
    TokenCounter,
    TokenCounterUnavailableError,
)
from ai_team_team.tool import Tool

from ..adapters import HandlerClientAdapter, ManagerDefaultClientAdapter, _read_native_tool_capability
from ..agent import Agent
from ..team import AgentTeam

if TYPE_CHECKING:
    from .facade import ATTManager


class RuntimeRegistry:
    """Owns model bindings, tool registration, tokenization, and capability views."""

    def __init__(self, manager: "ATTManager") -> None:
        self.manager = manager

    def register_tool(
        self,
        name: Any = None,
        description: Optional[str] = None,
        func: Optional[Callable[..., Any]] = None,
        schema: Optional[Any] = None,
        *,
        memory_capture: str = "metadata_only",
        execution_contract: Optional[Any] = None,
        executor: str = "callable",
        resource_resolver: Optional[Callable[..., Any]] = None,
        retry_safe: bool = False,
        result_storage: str = "protected",
    ):
        """Registers a custom utility tool to all teams."""
        manager = self.manager
        tool = Tool(name, description, func, schema, memory_capture=memory_capture, execution_contract=execution_contract,
                    executor=executor, resource_resolver=resource_resolver, retry_safe=retry_safe, result_storage=result_storage)
        manager._executions.validate_binding(tool)
        manager.global_tools[tool.name] = tool
        # Bind to existing teams
        for team in manager.teams.values():
            if team.team_kind == "ordinary":
                team.tools[tool.name] = tool

    def register_tool_auditor(self, tool_name: str, auditor_func: Callable[..., Tuple[bool, str]]):
        """Registers an auditing hook executed before specific tool calls."""
        manager = self.manager
        manager.tool_auditors[tool_name] = auditor_func

    def register_model(
        self,
        name: str,
        config: Dict[str, Any],
        client: Optional[Any] = None,
    ):
        """Registers a unified model configuration (e.g. metadata, type, ai_note)."""
        manager = self.manager
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Model alias must be a non-empty string.")
        if not isinstance(config, dict):
            raise ValueError("Model configuration must be a dictionary.")
        with manager._resources.mutation():
            if client is not None:
                manager.register_llm_client(name, client)
            manager.model_configs[name] = dict(config)
            manager._auto_save(configs=True)

    def register_llm_client(self, alias: str, client: Any) -> None:
        """Binds one stable alias to one runtime client identity."""
        manager = self.manager
        if not isinstance(alias, str) or not alias.strip():
            raise ValueError("LLM client alias must be a non-empty string.")
        if client is None:
            raise ValueError("LLM client cannot be None.")
        conflicting = [
            name
            for name, registered in manager.llm_clients.items()
            if registered is client and name != alias
        ]
        if conflicting:
            raise ValueError(
                f"LLM client is already registered as {conflicting[0]!r}; "
                "one client identity may have only one stable alias."
            )
        existing = manager.llm_clients.get(alias)
        if existing is not None and existing is not client:
            raise ValueError(f"LLM client alias {alias!r} is already bound to another client.")
        manager.llm_clients[alias] = client

    def register_generator_handler(self, handler: Callable[..., str]):
        """Registers a global callback handler for generating text from a model alias."""
        manager = self.manager
        manager.generator_handler = handler

    def _generator_binds_alias(self, alias: str, model_configs: Mapping[str, Any] | None = None) -> bool:
        manager = self.manager
        configs = manager.model_configs if model_configs is None else model_configs
        return callable(manager.generator_handler) and (alias == "default" or alias in configs)

    def has_model_binding(self, alias: str, *, model_configs: Mapping[str, Any] | None = None) -> bool:
        """Check a stable alias against live providers and the relevant configuration."""
        return self.manager.llm_clients.get(alias) is not None or self._generator_binds_alias(alias, model_configs)

    def client_for_alias(self, alias: str) -> Any:
        """Resolve a configured alias through the same rule used to validate it."""
        manager = self.manager
        client = manager.llm_clients.get(alias)
        if client is not None:
            return client
        if not self._generator_binds_alias(alias):
            return None
        if alias == "default":
            return ManagerDefaultClientAdapter(manager)
        adapter = HandlerClientAdapter(alias, manager.generator_handler)
        adapter._supports_native = manager.model_configs[alias].get("supports_native_tool_calling") is True
        return adapter

    def register_token_counter(
        self,
        model_alias: str,
        counter: Callable[[str], Union[int, Awaitable[int]]],
    ) -> None:
        """Registers one runtime-only token counter for a stable model alias."""

        manager = self.manager
        if not isinstance(model_alias, str) or not model_alias.strip():
            raise ValueError("Model alias must be a non-empty string.")
        if not callable(counter):
            raise ValueError("Token counter must be callable.")
        manager.token_counters[model_alias] = counter

    @staticmethod
    def _coerce_token_count(value: Any) -> int:
        if isinstance(value, Mapping):
            for key in ("token_count", "input_tokens", "total_tokens", "tokens"):
                candidate = value.get(key)
                if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
                    return candidate
        else:
            for key in ("token_count", "input_tokens", "total_tokens", "tokens"):
                candidate = getattr(value, key, None)
                if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0:
                    return candidate
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        raise TypeError("Token counters must return a non-negative integer count.")

    async def resolve_file_token_counter(
        self,
        agent: Agent,
        tokenizer_fallback: str,
    ) -> Tuple[str, TokenCounter]:
        """Resolves one stable counter chain for the Agent's effective model."""

        manager = self.manager
        if manager._agents_by_id.get(agent.agent_id) is not agent or agent.lifecycle_state != "active":
            raise PermissionError("Model-facing file reads require an active registered Agent.")
        alias = manager.resolve_runtime_model_alias(agent.llm_client)
        candidates: List[Tuple[str, bool, Callable[[str], Any]]] = []

        tokenizer_name_or_path = manager.config.model_tokenizer_configs.get(alias)
        if tokenizer_name_or_path:
            try:
                tokenizer = await asyncio.to_thread(
                    self._load_tokenizer, tokenizer_name_or_path
                )
                candidates.append(
                    (
                        "registered_tokenizer",
                        False,
                        self._tokenizer_counter(tokenizer),
                    )
                )
            except Exception as exc:
                manager.logger.warning(
                    "Configured tokenizer for model %r is unavailable: %s.",
                    alias,
                    type(exc).__name__,
                )

        provider_counter = self._provider_token_counter(agent.llm_client)
        if provider_counter is not None:
            candidates.append(("provider_counter", False, provider_counter))

        host_counter = manager.token_counters.get(alias)
        if host_counter is not None:
            candidates.append(("host_counter", False, host_counter))

        if tokenizer_fallback == "conservative":
            candidates.append(
                (
                    "utf8_bytes_upper_bound",
                    True,
                    lambda text: len(text.encode("utf-8")),
                )
            )
        elif tokenizer_fallback != "strict":
            raise ValueError("tokenizer_fallback must be conservative or strict.")

        selected: Optional[Tuple[str, bool, Callable[[str], Any]]] = None

        async def count(text: str) -> TokenCountResult:
            nonlocal selected
            available = [selected] if selected is not None else candidates
            for candidate in available:
                if candidate is None:
                    continue
                method, estimated, counter = candidate
                try:
                    if inspect.iscoroutinefunction(counter):
                        value = counter(text)
                    else:
                        value = await asyncio.to_thread(counter, text)
                    if inspect.isawaitable(value):
                        value = await value
                    count_value = self._coerce_token_count(value)
                except Exception as exc:
                    if selected is not None:
                        raise TokenCounterUnavailableError(
                            "The selected token counter failed during file reading."
                        ) from exc
                    manager.logger.warning(
                        "Token counter %s for model %r is unavailable: %s.",
                        method,
                        alias,
                        type(exc).__name__,
                    )
                    continue
                selected = candidate
                return TokenCountResult(
                    count=count_value,
                    method=method,
                    estimated=estimated,
                    model_alias=alias,
                )
            raise TokenCounterUnavailableError()

        if not candidates:
            raise TokenCounterUnavailableError()
        return alias, count

    @staticmethod
    def _tokenizer_counter(tokenizer: Any) -> Callable[[str], Any]:
        """Builds a non-blocking counter for one loaded tokenizer."""

        async def count(text: str) -> int:
            def encode() -> int:
                return len(tokenizer.encode(text, add_special_tokens=False).ids)

            return await asyncio.to_thread(encode)

        return count

    def _load_tokenizer(self, tokenizer_name_or_path: str) -> Any:
        manager = self.manager
        tokenizer = manager._tokenizer_cache.get(tokenizer_name_or_path)
        if tokenizer is not None:
            return tokenizer
        from tokenizers import Tokenizer

        if tokenizer_name_or_path.endswith(".json") and os.path.exists(
            tokenizer_name_or_path
        ):
            tokenizer = Tokenizer.from_file(tokenizer_name_or_path)
        else:
            tokenizer = Tokenizer.from_pretrained(tokenizer_name_or_path)
        # Tokenizers 1.x separates the editable configuration from the encoder.
        compile_tokenizer = getattr(tokenizer, "compile", None)
        if callable(compile_tokenizer):
            tokenizer = compile_tokenizer()
        manager._tokenizer_cache[tokenizer_name_or_path] = tokenizer
        return tokenizer

    @staticmethod
    def _provider_token_counter(client: Any) -> Optional[Callable[[str], Any]]:
        """Returns the effective client's explicit provider counting method."""

        targets = [client]
        handler = getattr(client, "handler", None)
        if handler is not None:
            targets.append(handler)
        nested_manager = getattr(client, "manager", None)
        if nested_manager is not None:
            if nested_manager.generator_handler is not None:
                targets.append(nested_manager.generator_handler)
            root_client = getattr(nested_manager.root_ai, "llm_client", None)
            if root_client is not client:
                targets.append(root_client)
        for target in targets:
            try:
                declared = inspect.getattr_static(target, "count_tokens")
            except AttributeError:
                continue
            if declared is None:
                continue
            counter = getattr(target, "count_tokens", None)
            if callable(counter):
                return counter
        return None

    def count_tokens(self, text: str, model_alias: str) -> int:
        """Counts tokens for the given text using tokenizers or falls back to len(text)//4."""
        manager = self.manager
        if not text:
            return 0

        tokenizer_name_or_path = manager.config.model_tokenizer_configs.get(model_alias)
        if not tokenizer_name_or_path:
            tokenizer_name_or_path = manager.config.model_tokenizer_configs.get("default")

        if tokenizer_name_or_path:
            try:
                tokenizer = self._load_tokenizer(tokenizer_name_or_path)
                encoded = tokenizer.encode(text)
                return len(encoded.ids)
            except Exception as e:
                manager.logger.warning(
                    f"Tokenizer error for {tokenizer_name_or_path}: {e}. Falling back to character-based heuristic."
                )

        return max(1, len(text) // 4)

    def resolve_model_alias(self, llm_client: Any) -> str:
        """Returns a stable alias or fails instead of collapsing to default."""
        manager = self.manager
        if isinstance(llm_client, ManagerDefaultClientAdapter):
            return "default"
        if isinstance(llm_client, HandlerClientAdapter):
            alias = llm_client.model_name
            if llm_client.handler is manager.generator_handler and (
                alias == "default" or alias in manager.model_configs
            ):
                return alias

        aliases = [name for name, client in manager.llm_clients.items() if client is llm_client]
        if len(aliases) == 1:
            return aliases[0]
        if len(aliases) > 1:
            raise ValueError(
                "LLM client identity is registered under multiple aliases: "
                + ", ".join(sorted(aliases))
            )

        model_name = getattr(llm_client, "model_name", None)
        if isinstance(model_name, str) and manager.llm_clients.get(model_name) is llm_client:
            return model_name
        raise ValueError(
            "LLM client has no stable registered alias. Call "
            "register_llm_client(alias, client) before persistence."
        )

    def resolve_runtime_model_alias(self, llm_client: Any) -> str:
        """Resolves operational budgets without making an alias persistable."""
        manager = self.manager
        if isinstance(llm_client, ManagerDefaultClientAdapter) and manager.generator_handler is None:
            forwarded = manager.root_ai.llm_client
            if forwarded is llm_client or isinstance(forwarded, ManagerDefaultClientAdapter):
                raise ValueError("The default adapter has no concrete model binding.")
            return self.resolve_runtime_model_alias(forwarded)
        try:
            return manager.resolve_model_alias(llm_client)
        except ValueError:
            if llm_client is getattr(manager.root_ai, "llm_client", None):
                return "default"
            return "unregistered"

    def provider_binding(self, client):
        """Resolve the quota alias and concrete provider together."""
        if isinstance(client, ManagerDefaultClientAdapter):
            if self.manager.generator_handler is not None:
                client = HandlerClientAdapter("default", self.manager.generator_handler)
                client._supports_native = self.manager.model_configs.get("default", {}).get("supports_native_tool_calling") is True
            else:
                client = self.manager.root_ai.llm_client
                if isinstance(client, ManagerDefaultClientAdapter):
                    raise ValueError("The default adapter has no concrete provider.")
        return self.resolve_runtime_model_alias(client), client

    def register_preset(
        self, name: str, description: str, system_instructions: str, roles: List[Tuple[str, str]]
    ):
        """Registers a custom dynamic committee preset."""
        manager = self.manager
        with manager._resources.mutation():
            manager.presets[name] = {
                "description": description,
                "system_instructions": system_instructions,
                "roles": roles,
            }
            manager._auto_save(configs=True)

    def get_preset(self, name: str) -> dict:
        manager = self.manager
        return manager.presets.get(name, manager.presets["generic"])

    def register_tools_context(self, context: Dict[str, Any]):
        """Registers system dependencies/resources context for binding tools to AIs."""
        manager = self.manager
        safe_context = dict(context)
        safe_context.pop("att_manager", None)
        manager.tools_context.update(safe_context)
        manager.tools_context["att_manager"] = manager
        from ai_team_team.tool import get_default_tools

        # Bind generic tools to existing teams
        for team in manager.teams.values():
            if team.team_kind != "ordinary":
                continue
            team.tools.update(get_default_tools(manager.tools_context, team))
            # Also bind globally registered tools
            team.tools.update(manager.global_tools)

    def get_available_tools(
        self, team: Optional[AgentTeam], agent: Optional[Agent] = None
    ) -> Dict[str, Any]:
        """Returns the invocation-time team or identity-only personal tool view."""
        manager = self.manager
        if team is None:
            from ai_team_team.tool import get_default_tools
            personal_names = {
                "list_entities", "search_entities", "inspect_entity",
                "list_agent_inbox", "mark_agent_inbox_read", "open_agent_mail",
                "submit_governance_choice", "list_governance_requests",
                "propose_team_formation", "prepare_team_formation_draft", "inspect_team_formation_draft",
                "publish_team_formation_draft", "create_team_from_formation", "revise_team_formation",
                "abandon_team_formation", "decide_team_formation_late_join", "inspect_migration_request",
                "list_health_incidents", "inspect_health_incident", "claim_health_incident", "acknowledge_health_incident",
                "inspect_team_formation", "respond_team_invitation",
                "list_private_files", "read_private_file", "write_private_file",
                "list_personal_file_archives", "list_archived_library_files", "read_archived_library_file",
                "delete_private_file", "move_private_file", "search_memories",
                "recall_memory", "keep_memory_in_context", "forget_memory", "list_public_libraries",
            }
            tools = {
                name: tool
                for name, tool in get_default_tools(manager.tools_context, agent).items()
                if name in personal_names
            }
            tools.update({name: tool for name, tool in manager.global_tools.items()
                          if tool.execution_contract.required_scope != "agent_team"})
            if not manager.config.episodic_memory.enabled:
                for name in {"search_memories", "recall_memory", "keep_memory_in_context", "forget_memory"}:
                    tools.pop(name, None)
            if not manager.config.enable_dynamic_delegation:
                for name in {"propose_team_formation", "publish_team_formation_draft", "create_team_from_formation"}:
                    tools.pop(name, None)
            if manager._activity.current.get() is not None:
                from ai_team_team.tool.chat import build_chat_tools
                tools.update(build_chat_tools(manager))
            return tools
        if team.team_kind == "supervisory":
            return {}
        tools = dict(getattr(team, "tools", {}) or {})
        if (
            not manager.config.enable_dynamic_delegation
            or team.depth >= manager.config.max_delegation_depth
        ):
            tools.pop("dispatch_subagent", None)
        if not manager.config.enable_dynamic_delegation:
            for name in {"propose_team_formation", "publish_team_formation_draft", "create_team_from_formation"}:
                tools.pop(name, None)
        if team.parent_team is None and manager.find_parent_team(team) is None:
            tools.pop("delegate_escalation", None)
        if not manager.config.enable_membership_voting:
            from ai_team_team.tool.effects import MEMBERSHIP_VOTE_TOOLS

            for name in MEMBERSHIP_VOTE_TOOLS:
                tools.pop(name, None)
        manager._memory.ensure_enabled()
        if not manager.config.episodic_memory.enabled:
            for name in {
                "search_memories",
                "recall_memory",
                "keep_memory_in_context",
                "forget_memory",
            }:
                tools.pop(name, None)
        else:
            from ai_team_team.tool.memory import build_memory_tools

            tools.update(build_memory_tools(manager))
        if manager._activity.current.get() is not None:
            from ai_team_team.tool.chat import build_chat_tools
            tools.update(build_chat_tools(manager, team_scope=True))
        return tools

    def probe_native_tool_capability(
        self,
        client: Any,
        *,
        agent: Optional[Agent] = None,
        team: Optional[AgentTeam] = None,
    ) -> bool:
        """Safely probes a synchronous native-tool capability contract."""
        manager = self.manager
        try:
            return _read_native_tool_capability(client)
        except Exception as exc:
            payload = {
                "agent_id": agent.agent_id if agent else None,
                "team_id": team.team_id if team else None,
                "error_type": type(exc).__name__,
            }
            manager.logger.info(
                "Native tool capability probe failed for Agent %s: %s",
                payload["agent_id"],
                type(exc).__name__,
            )
            manager._emit_callback("on_system_event", "tool_capability_probe_failed", payload)
            return False
