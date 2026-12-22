"""Static contract exercised by mypy against the installed public package."""

from typing import Any, Dict, List, Optional, Union

from typing_extensions import assert_type

from ai_team_team import (
    ATTConfig,
    ATTManager,
    Agent,
    AgentTeam,
    InteractionResult,
    InteractionStatus,
    FileReadConfig,
    FileReadResult,
    LLMClientProto,
    LLMResponse,
    TokenCountingClientProto,
    Tool,
    ToolResult,
    TeamFormationRequest,
)


class ThirdPartyProviderAdapter:
    """Minimal provider-neutral adapter implemented by a package consumer."""

    async def generate(
        self,
        prompt: Union[str, List[Dict[str, Any]]],
        system_instruction: Optional[str] = None,
        tools: Optional[List[Tool]] = None,
        max_output_tokens: Optional[int] = None,
        temperature: float = 0.7,
        require_json: bool = False,
    ) -> LLMResponse:
        del prompt, system_instruction, tools, max_output_tokens, temperature
        del require_json
        return LLMResponse(text="done")

    def supports_native_tool_calling(self) -> bool:
        return True

    def supports_output_token_limit(self) -> bool:
        return True

    def count_tokens(self, text: str) -> int:
        return len(text)


client: LLMClientProto = ThirdPartyProviderAdapter()
counting_client: TokenCountingClientProto = ThirdPartyProviderAdapter()
config = ATTConfig(model_token_limits={"default": 4096})
tool = Tool(name="noop", description="No operation.", func=lambda: None)

assert_type(client, LLMClientProto)
assert_type(counting_client, TokenCountingClientProto)
assert_type(config.file_read, FileReadConfig)
assert_type(config.model_token_limits["default"], int)
assert_type(tool.json_schema, Dict[str, Any])
assert_type(ToolResult("call-1", "noop", "done"), ToolResult)
assert_type(InteractionResult, type[InteractionResult])
assert_type(FileReadResult, type[FileReadResult])


async def observe_personal_instruction(manager: ATTManager, agent: Agent) -> None:
    result = await manager.execute_agent_interaction(agent, "Review the notes.")
    assert_type(result, InteractionResult)
    assert_type(result.status, InteractionStatus)
    assert_type(result.message_id, str | None)


def create_shared_memberships(
    manager: ATTManager,
    creator: Agent,
    shared: Agent,
    new_members: Dict[str, Dict[str, Any]],
) -> tuple[AgentTeam, AgentTeam]:
    """Exercise explicit trusted-host topology initialization."""
    proposal = manager.create_agent_team(
        creator,
        member_configs=new_members,
        existing_members=[shared],
    )
    assert_type(proposal, AgentTeam | TeamFormationRequest)
    by_object = manager.bootstrap_agent_team(
        creator,
        member_configs=new_members,
        existing_members=[shared],
    )
    by_id = manager.bootstrap_agent_team(
        creator,
        member_configs=new_members,
        existing_member_ids=[shared.agent_id],
    )
    return by_object, by_id


async def create_with_receipt(manager: ATTManager, creator: Agent, invitee: Agent) -> None:
    team_or_proposal = await manager.create_agent_team_async(
        creator, existing_member_ids=[invitee.agent_id], member_count=3,
    )
    assert_type(team_or_proposal, AgentTeam | TeamFormationRequest)
