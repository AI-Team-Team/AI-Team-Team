import asyncio
import gc
import inspect
import json
from typing import TYPE_CHECKING, Union, List, Dict, Optional, Any, Callable
from ai_team_team.core.response import ToolCall, LLMResponse
from ai_team_team.core.exceptions import ModelProtocolError

if TYPE_CHECKING:
    from ai_team_team.core.manager import ATTManager
    from ai_team_team.tool import Tool


_MISSING_PROBE = object()


def _close_unowned_probe_coroutine(value: Any) -> None:
    if inspect.iscoroutine(value):
        if inspect.getcoroutinestate(value) != inspect.CORO_CREATED:
            return
    elif inspect.isgenerator(value):
        if inspect.getgeneratorstate(value) != inspect.GEN_CREATED:
            return
    else:
        return
    # A scheduled Task can own an unstarted coroutine on another event loop.
    if not any(isinstance(owner, asyncio.Task) and asyncio.Task.get_coro(owner) is value
               for owner in gc.get_referrers(value)):
        value.close()


def _read_native_tool_capability(target: Any, *, fallback: bool = False) -> bool:
    """Read a synchronous capability declaration with a fallback for an absent probe."""
    name = "supports_native_tool_calling"
    try:
        probe = getattr(target, name)
    except AttributeError:
        # A declared descriptor can raise AttributeError while being read.
        if inspect.getattr_static(target, name, _MISSING_PROBE) is _MISSING_PROBE:
            return fallback
        raise
    if not callable(probe):
        if inspect.isawaitable(probe):
            _close_unowned_probe_coroutine(probe)
        raise TypeError("supports_native_tool_calling must be callable.")
    if inspect.iscoroutinefunction(probe):
        raise TypeError("supports_native_tool_calling() must be synchronous.")

    result = probe()
    if inspect.isawaitable(result):
        _close_unowned_probe_coroutine(result)
        raise TypeError("supports_native_tool_calling() must be synchronous.")
    if result is True or result is False:
        return result
    raise TypeError("supports_native_tool_calling() must return a literal boolean.")


class HandlerClientAdapter:
    """Wraps a global generator handler callback to conform to LLMClientProto."""
    def __init__(self, model_name: str, handler: Callable[..., str]):
        self.model_name = model_name
        self.handler = handler
        self._supports_native = False

    def supports_native_tool_calling(self) -> bool:
        return _read_native_tool_capability(self.handler, fallback=self._supports_native is True)

    def supports_output_token_limit(self) -> Any:
        try:
            signature = inspect.signature(self.handler)
        except (TypeError, ValueError):
            return False
        if (
            "max_output_tokens" in signature.parameters
            or "max_tokens" in signature.parameters
        ):
            # The adapter itself accepts max_output_tokens and translates it
            # to the handler's concrete parameter below.
            return "max_output_tokens"
        if any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        ):
            return "max_output_tokens"
        return False

    async def generate(
        self,
        prompt: Union[str, List[Dict[str, Any]]],
        system_instruction: Optional[str] = None,
        tools: Optional[List["Tool"]] = None,
        max_output_tokens: Optional[int] = None,
        temperature: float = 0.3,
        require_json: bool = False,
        *,
        _prepare_dispatch: Optional[Callable[..., Any]] = None,
    ) -> LLMResponse:
        try:
            sig = inspect.signature(self.handler)
        except (TypeError, ValueError):
            sig = None
        kwargs = {
            "model_name": self.model_name,
            "prompt": prompt,
            "system_instruction": system_instruction,
            "temperature": temperature,
            "require_json": require_json
        }
        if sig is not None and (
            "tools" in sig.parameters
            or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in sig.parameters.values()
            )
        ):
            kwargs["tools"] = tools
        if sig is not None and max_output_tokens is not None:
            if "max_output_tokens" in sig.parameters:
                kwargs["max_output_tokens"] = max_output_tokens
            elif "max_tokens" in sig.parameters:
                kwargs["max_tokens"] = max_output_tokens
            elif any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in sig.parameters.values()
            ):
                kwargs["max_output_tokens"] = max_output_tokens

        from .utils import _invoke_provider
        res = await _invoke_provider(self.handler, kwargs, prepare_dispatch=_prepare_dispatch)
        
        if isinstance(res, LLMResponse):
            return res
        elif isinstance(res, str):
            return LLMResponse(text=res)
        elif isinstance(res, dict):
            usage = res.get("usage")

            def invalid_response(reason: str) -> ModelProtocolError:
                return ModelProtocolError(reason, response_received=True, usage=usage)

            text = res.get("text")
            t_calls = []
            calls = res.get("tool_calls", [])
            if not isinstance(calls, list):
                raise invalid_response("The native tool-call collection must be a list.")
            for tc in calls:
                if not isinstance(tc, dict) or not isinstance(tc.get("function", {}), dict):
                    raise invalid_response("A native tool call must contain an object function envelope.")
                function = tc.get("function") or {}
                name = tc.get("name") or function.get("name")
                arguments = tc.get("arguments", function.get("arguments", {}))
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError as exc:
                        raise invalid_response("Native tool arguments contain invalid JSON.") from exc
                if not isinstance(arguments, dict):
                    raise invalid_response("Native tool arguments must be a JSON object.")
                t_calls.append(ToolCall(
                    call_id=tc.get("id"),
                    name=name,
                    arguments=arguments,
                    raw=tc.get("raw")
                ))
            return LLMResponse(
                text=text,
                tool_calls=t_calls,
                usage=usage,
            )
            
        raise ValueError(f"Invalid response type returned by generator handler: {type(res)}")

class ManagerDefaultClientAdapter:
    """Wraps the manager's default global generator handler callback."""
    def __init__(self, manager: 'ATTManager'):
        self.manager = manager

    def supports_native_tool_calling(self) -> bool:
        _, client = self.manager._runtime.provider_binding(self)
        return _read_native_tool_capability(client)

    def supports_output_token_limit(self) -> Any:
        target = self.manager.generator_handler
        if target is not None:
            return HandlerClientAdapter(
                "default", target
            ).supports_output_token_limit()
        root_client = getattr(self.manager.root_ai, "llm_client", None)
        if root_client is not None and root_client is not self:
            from .utils import _output_limit_parameter

            return (
                "max_output_tokens"
                if _output_limit_parameter(root_client)
                else False
            )
        return False

    async def generate(
        self,
        prompt: Union[str, List[Dict[str, Any]]],
        system_instruction: Optional[str] = None,
        tools: Optional[List["Tool"]] = None,
        max_output_tokens: Optional[int] = None,
        temperature: float = 0.3,
        require_json: bool = False
    ) -> LLMResponse:
        _, client = self.manager._runtime.provider_binding(self)
        if client is None:
            raise ValueError("No default client or generator handler configured on ATTManager.")
        generate = client.generate
        kwargs = {
            "prompt": prompt,
            "system_instruction": system_instruction,
            "temperature": temperature,
            "require_json": require_json,
        }
        try:
            signature = inspect.signature(generate)
        except (TypeError, ValueError):
            signature = None
        if signature is not None and (
            "tools" in signature.parameters
            or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            )
        ):
            kwargs["tools"] = tools
        from .utils import _invoke_sync_provider, _output_limit_parameter

        output_parameter = _output_limit_parameter(client)
        if output_parameter and max_output_tokens is not None:
            kwargs[output_parameter] = max_output_tokens
        result = (generate(**kwargs) if inspect.iscoroutinefunction(generate)
                  else await _invoke_sync_provider(generate, **kwargs))
        if inspect.isawaitable(result):
            result = await result
        return result
