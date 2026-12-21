"""Поддельный клиент OpenAI: отдаёт заданные ответы или ошибки, ничего не отправляет."""

from types import SimpleNamespace

import httpx
import openai


def usage(inp=1000, out=200, cached=0, reasoning=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out,
                           input_tokens_details=SimpleNamespace(cached_tokens=cached),
                           output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning))


def message(text="ok", u=None):
    return SimpleNamespace(output=[SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text=text)])],
                           output_text=text, status="completed", usage=u or usage())


def server_error():
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    return openai.InternalServerError("boom", response=httpx.Response(500, request=req), body=None)


class _Responses:
    def __init__(self, script, log):
        self.script, self.log = script, log

    def create(self, **kw):
        self.log.append(kw)
        is_triage = (kw.get("text") or {}).get("format", {}).get("name") == "triage"
        idx = next((i for i, x in enumerate(self.script) if getattr(x, "_triage", False) == is_triage), None)
        if idx is None:
            raise AssertionError(f"fake script has no {'triage' if is_triage else 'model'} response left")
        item = self.script.pop(idx)
        if isinstance(item, Exception):
            raise item
        return item


class FakeOpenAI:
    def __init__(self, script):
        self.calls: list[dict] = []
        self.responses = _Responses(script, self.calls)


class _Item(SimpleNamespace):
    def model_dump(self, exclude_none=True):
        return {k: v for k, v in vars(self).items() if v is not None or not exclude_none}


def fcall(name, args=None, call_id=None):
    import json
    return _Item(type="function_call", name=name, arguments=json.dumps(args or {}, ensure_ascii=False),
                 call_id=call_id or f"call_{name}")


def calls(*items, u=None):
    """Ответ модели, в котором только вызовы инструментов."""
    return SimpleNamespace(output=list(items), output_text="", status="completed", usage=u or usage())


def triage(lang="ru", intent="client", signal="none", b2b="unknown"):
    import json
    m = message(json.dumps({"language": lang, "intent": intent, "signal": signal, "b2b": b2b}), u=usage(100, 20))
    m._triage = True
    return m
