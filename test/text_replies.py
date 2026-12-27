"""Provider-shaped fixtures for the Text ReAct JSON protocol."""

import json


def tool_reply(name, /, **arguments):
    return json.dumps({"type": "tool_call", "name": name, "arguments": arguments}, ensure_ascii=False, allow_nan=False)


def answer_reply(content):
    return json.dumps({"type": "answer", "content": content}, ensure_ascii=False)
