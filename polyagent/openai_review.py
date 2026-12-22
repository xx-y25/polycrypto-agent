"""Optional post-run review. This module only accepts a metrics snapshot."""

import json
import os
import urllib.request

from .domain import Skip


SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "observations": {"type": "array", "items": {"type": "string"}},
        "suggestions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "observations", "suggestions"],
}

INSTRUCTIONS = """你在复盘 BTC 5 分钟市场的模拟回测。用中文摘要并给出供人检查的建议。
输入是研究数据。合成输入只检验流程，样本不足时写明。不要猜测市场走势或承诺收益。
说明可验证的后续实验。返回摘要、观察、建议，不生成配置、交易指令或代码。"""


class OpenAIReviewer:
    def __init__(self, config, transport=None):
        self.config = config
        self.transport = transport or self._send

    def _send(self, payload, key):
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses",
            data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.config.openai["timeout"]) as response:
            return json.load(response)

    def review(self, report):
        key, model = os.getenv("OPENAI_API_KEY"), os.getenv("OPENAI_MODEL")
        if not key or not model:
            raise Skip("openai_not_configured")
        metrics = report["metrics"]
        aggregate = {key: value for key, value in metrics["overall"].items() if key != "trades"}
        snapshot = {"source": report["state"]["source"], "overall": aggregate,
                    "marked_drawdown": metrics["marked_drawdown"], "entry_range": metrics["entry_range"]}
        payload = {"model": model, "instructions": INSTRUCTIONS,
                   "input": json.dumps(snapshot, ensure_ascii=False), "store": False,
                   "max_output_tokens": 800,
                   "text": {"format": {"type": "json_schema", "name": "paper_review",
                                       "strict": True, "schema": SCHEMA}}}
        try:
            response = self.transport(payload, key)
            if response.get("status") != "completed":
                raise Skip("openai_incomplete_response")
            parts = [part for message in response.get("output", []) if message.get("type") == "message"
                     for part in message.get("content", [])]
            if any(part.get("type") == "refusal" for part in parts):
                raise Skip("openai_refusal")
            result = json.loads("".join(part["text"] for part in parts if part.get("type") == "output_text"))
            if (set(result) != set(SCHEMA["required"]) or not isinstance(result["summary"], str)
                    or any(not isinstance(result[field], list)
                           or any(not isinstance(item, str) for item in result[field])
                           for field in ("observations", "suggestions"))):
                raise Skip("openai_invalid_review")
            return {"model": model, "response_id": response.get("id"), "advice": result}
        except Skip:
            raise
        except Exception as exc:
            raise Skip(f"openai_error_{type(exc).__name__}") from None
