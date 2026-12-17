"""One-iteration shortcut for a freshly observed computer screen."""

from copy import deepcopy
from dataclasses import dataclass, replace
import json
import re

from ..providers import ReasoningConfig

from ..handlers.model import ChatToolCall


COMPUTER_SPEC = {
    "type": "function",
    "function": {
        "name": "computer",
        "description": (
            "Prefer this for one action on the latest screenshot. Device and frame are already bound. "
            "Click the visual center of each target in screenshot pixels from top left, type text, or press a key. Only click takes x,y. For type send only action and text to the focused field. Use cyan x,y labels when present. "
            "First check whether the requested outcome is already visible. If complete, answer and stop. Never repeat a completed action. "
            "Stop if unsure. Verify the resulting image."
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["action"],
            "oneOf": [
                {"properties": {"action": {"const": kind}}, "required": fields, "maxProperties": len(fields) + 1}
                for kind, fields in (("click", ["x", "y"]), ("type", ["text"]), ("keypress", ["key"]))
            ],
            "properties": {
                "action": {"type": "string", "enum": ["click", "type", "keypress"]},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "text": {"type": "string"},
                "key": {"type": "string", "enum": ["enter", "tab", "escape", "backspace"]},
            },
        },
    },
}


BATCH_SPEC = deepcopy(COMPUTER_SPEC)
_batch = BATCH_SPEC["function"]
_batch["description"] += (
    " Use exactly one computer call. For a stable layout prefer action=batch with 2-6 ordered actions. "
    "For more than six steps, do a prefix and continue from the returned screenshot. Never skip steps to fit. Use Enter only last. Split at navigation, dialogs or uncertain state. Never retry partial input."
)
_batch["parameters"]["oneOf"].append(
    {"properties": {"action": {"const": "batch"}}, "required": ["actions"], "maxProperties": 2}
)
_params = _batch["parameters"]["properties"]
_params["action"]["enum"].append("batch")
_params["actions"] = {"type": "array", "minItems": 2, "maxItems": 6,
                      "items": COMPUTER_SPEC["function"]["parameters"]}


def computer_request(call: ChatToolCall) -> dict | None:
    if call.name != "device":
        return None
    args = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
    if isinstance(args, dict) and args.get("action") == "call" and args.get("capability") == "computer":
        return args
    return None


@dataclass(frozen=True)
class ComputerFrame:
    device_id: str
    frame_id: str
    supports_batch: bool = False
    initial_screen: bool = False

    def fast_action(self, task: str, configured: ReasoningConfig | None) -> bool:
        """Only shortcut short, explicit motor instructions on an initial frame."""
        if configured is not None or not self.initial_screen or not 0 < len(task) <= 180:
            return False
        if re.search(r"分析|判断|选择合适|如果|检查是否|支付|删除|发送|购买|密码|"
                     r"\b(if|analy[sz]e|choose|compare|decide|pay|delete|send|buy|password)\b", task, re.I):
            return False
        return bool(re.search(r"点击|单击|输入|按下|\b(click|type|press)\b", task, re.I))

    @property
    def spec(self) -> dict:
        return BATCH_SPEC if self.supports_batch else COMPUTER_SPEC

    def expand(self, call: ChatToolCall) -> ChatToolCall:
        # Resolve before guards, telemetry and execution. No model-supplied routing.
        args = computer_request(call)
        if args and args.get("device_id") == self.device_id:
            params = args.get("params")
            if (isinstance(params, dict) and "frame_id" not in params
                    and params.get("action") in ("click", "type", "keypress", "batch")):
                bound = dict(args, params=dict(params, frame_id=self.frame_id))
                return replace(call, arguments=json.dumps(bound, ensure_ascii=False))
        if call.name != "computer":
            return call
        params = json.loads(call.arguments)
        params["frame_id"] = self.frame_id
        arguments = dict(action="call", device_id=self.device_id, capability="computer", params=params)
        return replace(call, name="device", arguments=json.dumps(arguments, ensure_ascii=False))
