"""Hub 写入协议的结构校验和入队前净化。"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from memhub.hub.redact import (
    is_private_turn,
    strip_image_payloads,
    sanitize_spans,
)

Id = Annotated[str, Field(pattern=r"\S")]
Span = tuple[StrictInt, StrictInt]
Use = Literal["normal", "quiet", "archived", "outdated"]


class _Session(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client: Id
    session: Id


class _Origin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Id
    role: Literal["user", "assistant"]
    at: StrictInt
    actor: Id | None = None


class _Source(_Session, _Origin):
    pass


class _Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    memory_id: Id
    span: Span | None = None


def _check_span(span: Span | None, content: str) -> None:
    if span is not None and not 0 <= span[0] < span[1] <= len(content):
        raise ValueError("span is outside the message")


class _Message(_Origin):
    content: Id
    references: list[_Reference] | None = None
    denied_spans: list[Span] | None = None

    @model_validator(mode="after")
    def check_references(self):
        if self.references and self.role != "assistant":
            raise ValueError("only assistant messages can carry references")
        if self.denied_spans is not None and self.role != "user":
            raise ValueError("only user messages can carry denied_spans")
        for span in self.denied_spans or ():
            _check_span(span, self.content)
        for ref in self.references or ():
            _check_span(ref.span, self.content)
        return self


class HubContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recent: str | None = None
    role: str | None = None
    task: str | None = None
    objects: list[Id] | None = None
    conditions: dict[str, str] | None = None


class _Relation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_type: Literal["version", "entity"]
    origin: Id = Field(alias="from")
    relation: Id
    to_type: Literal["version", "entity"]
    to: Id
    basis: Id


_ACTION_FIELDS = {
    "auto": set(),
    "remember": set(),
    "correct": {"target", "replacement"},
    "quiet": {"target", "expected_use"},
    "resume": {"target", "expected_use"},
    "outdated": {"target", "expected_use"},
    "archive": {"target", "expected_use"},
    "tag": {"target", "before", "after"},
    "relink": {"target", "before", "after"},
    "archive_project": {"object_id"},
}
_PARAMETERS = set.union(*_ACTION_FIELDS.values())


def is_shared(payload: dict) -> bool:
    return any(payload.get(key) is not None for key in ("mode", "source", "context", "requester_id"))


class HubWriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = ""
    messages: list[dict] | None = None
    session_id: str = ""
    memory_at: int | None = None
    request_id: Id
    raw_only: bool = False
    workspace_id: str | None = None
    branch: str | None = None
    tool_signals: list[dict] | None = None
    tool_files: list[str] | None = None
    assistant_models: list[str] | None = None
    wait: bool = False

    mode: str | None = None
    source: _Source | _Session | None = None
    requester_id: Id | None = None
    span: Span | None = None
    context: HubContext | None = None
    target: Id | None = None
    replacement: Id | None = None
    expected_use: Use | None = None
    object_id: Id | None = None
    before: _Relation | list[str] | None = None
    after: _Relation | list[str] | None = None
    file_version: Id | None = None
    page: Annotated[StrictInt, Field(ge=1)] | None = None
    excerpt: Id | None = None

    @model_validator(mode="before")
    @classmethod
    def legacy_fields(cls, data):
        # 原入口忽略附加字段。声明了档案操作的请求仍严格校验，不能静默降级。
        if isinstance(data, dict) and not data.keys() & {
            "mode", "source", "context", "requester_id", "span", "file_version", "page", "excerpt", *_PARAMETERS
        }:
            return {k: v for k, v in data.items() if k in cls.model_fields}
        return data

    @model_validator(mode="after")
    def check_write(self):
        if self.mode in ("extract_file", "attach"):
            allowed = {"mode", "request_id", "wait", "raw_only", "file_version", "page", "span"}
            if self.mode == "attach":
                allowed.update(("target", "excerpt"))
                if not self.target:
                    raise ValueError("attach requires a fixed target")
            if self.model_fields_set - allowed or self.raw_only or not self.file_version:
                raise ValueError("invalid file operation")
            if self.span and not 0 <= self.span[0] < self.span[1]:
                raise ValueError("invalid file span")
            return self
        if self.model_fields_set & {"file_version", "page", "excerpt"}:
            raise ValueError("unexpected file parameters")
        if "mode" in self.model_fields_set and self.mode is None:
            raise ValueError("invalid write mode")
        if self.content and self.messages and (self.mode or self.source or self.context or self.requester_id):
            raise ValueError("content and messages are mutually exclusive")
        mode = self.mode if self.mode is not None else "auto"
        if self.mode is not None and not self.content.strip() and not self.messages:
            raise ValueError("shared write requires content or messages")
        if self.tool_files is not None and (mode != "auto" or not self.source or not self.messages):
            raise ValueError("tool_files requires a located automatic turn")
        if mode not in _ACTION_FIELDS:
            raise ValueError("invalid write mode")
        provided = self.model_fields_set & _PARAMETERS
        if mode == "correct" and self.expected_use == "outdated":
            provided.discard("expected_use")
        if provided != _ACTION_FIELDS[mode] or any(
            getattr(self, name) is None for name in provided - {"before", "after"}
        ):
            raise ValueError("invalid parameters for write mode")
        if mode == "tag":
            for tags in (self.before, self.after):
                if not isinstance(tags, list) or any(
                    not t or t != t.strip() or not t.isprintable() for t in tags
                ):
                    raise ValueError("tag requires two arrays of nonempty printable labels")
        if mode == "relink":
            if isinstance(self.before, list) or isinstance(self.after, list):
                raise ValueError("relink requires relation objects")
            edges = [edge for edge in (self.before, self.after) if edge]
            if not edges or any(edge.basis != self.target for edge in edges):
                raise ValueError("relink requires a relation supported by target")
        if mode != "auto":
            if self.raw_only or not isinstance(self.source, _Source) or self.source.role != "user":
                raise ValueError("explicit operations require a single user source")
        elif self.span is not None:
            raise ValueError("auto takes complete messages")
        if not self.source and self.messages and (self.mode or self.context or self.requester_id):
            for message in self.messages:
                if (not isinstance(message.get("content"), str)
                        or message.get("role") not in (None, "user", "assistant", "unknown")
                        or set(message) - {"role", "content"}):
                    raise ValueError("unlocated messages require plain dialogue")
        _check_span(self.span, self.content)
        if self.source is not None:
            if isinstance(self.source, _Source):
                if not self.content.strip():
                    raise ValueError("single source requires content")
            elif not self.messages:
                raise ValueError("session requires messages")
            else:
                seen = set()
                for message in self.messages:
                    msg = _Message.model_validate(message)
                    if msg.message in seen:
                        raise ValueError("duplicate source message")
                    seen.add(msg.message)
        return self


def _clean(value, redact=True):
    """清理上下文、模型和旧工具消息内的文本，保留结构和原有字段。"""
    if isinstance(value, str):
        return sanitize_spans(value, [], redact=redact)[0]
    if isinstance(value, dict):
        return {_clean(k, redact): _clean(v, redact) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(item, redact) for item in value]
    return value


def prepare_write(payload: dict, *, redact: bool = True) -> dict | None:
    """接收已校验的请求，返回可直接入队的副本。工作区过滤和规范化由路由执行。"""
    content = payload.get("content", "")
    messages = payload.get("messages")
    if is_private_turn(content, messages):
        return None
    result = {key: value for key, value in payload.items() if key != "wait" and value is not None}
    result.setdefault("raw_only", False)
    result.setdefault("session_id", "")
    if is_shared(payload):
        result["mode"] = payload.get("mode") or "auto"
    if content:
        content, (span,) = sanitize_spans(content, [payload.get("span")], redact=redact)
        if span is not None:
            if not content[span[0]:span[1]].strip():
                return None
            result["span"] = span
    result["content"] = content
    if messages and is_shared(payload):
        cleaned = []
        for message in messages:
            refs = message.get("references") or []
            denied = message.get("denied_spans") or []
            text, spans = sanitize_spans(message["content"], denied or [ref.get("span") for ref in refs], redact=redact)
            if not text.strip():
                continue
            item = {k: v for k, v in message.items() if k not in ("references", "denied_spans") and v is not None}
            item["content"] = text
            if denied:
                remaining = [span for span in spans if text[slice(*span)].strip()]
                if remaining:
                    item["denied_spans"] = remaining
            if refs:
                mapped = [
                    dict(ref, span=span) if span else {"memory_id": ref["memory_id"]}
                    for ref, span in zip(refs, spans)
                    if span is None or text[span[0]:span[1]].strip()
                ]
                if mapped:
                    item["references"] = mapped
            cleaned.append(item)
        messages = cleaned
    elif messages:
        messages = _clean(strip_image_payloads(messages), redact)
        messages = [m for m in messages if m.get("content") or m.get("tool_calls")]
    if not content.strip() and not messages:
        return None
    result["messages"] = messages
    if result.get("source"):
        # 以首条本人发言排队，不能让离线补交时间替代事件发生时间。
        selected = result["source"]
        if messages:
            selected = next((m for m in messages if m["role"] == "user"), messages[0])
        result["memory_at"] = selected["at"]
    if result.get("mode") == "relink":
        result.update(before=payload["before"], after=payload["after"])
    for field in ("replacement", "context", "tool_signals", "tool_files", "before", "after"):
        if field in result:
            result[field] = _clean(payload[field], redact if field in ("replacement", "context") else True)
    if "replacement" in result and not result["replacement"].strip():
        return None
    if payload.get("assistant_models"):
        result["assistant_models"] = list(dict.fromkeys(
            model for item in payload["assistant_models"] if (model := _clean(item).strip())
        )) or None
    return result


def locate_unattributed(payload: dict) -> None:
    """缺少来源的新版自动请求只保证同号重放，时间由队列固定。"""
    key = payload["request_id"]
    source = {"client": "hub", "session": payload["session_id"] or key}
    payload["source"] = source
    if payload["messages"]:
        payload["messages"] = [
            {"message": f"{key}:{index}", "at": payload["memory_at"],
             "role": msg.get("role") or "unknown", "content": msg["content"]}
            for index, msg in enumerate(payload["messages"])
        ]
    else:
        source.update(message=f"{key}:0", role="unknown", at=payload["memory_at"])
