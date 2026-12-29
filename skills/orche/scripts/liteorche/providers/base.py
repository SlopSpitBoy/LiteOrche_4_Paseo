"""Shared provider capabilities and normalized stream events."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Optional, get_args

ApprovalScope = Literal['command', 'sandbox', 'none']
EventType = Literal['SESSION_STARTED', 'MESSAGE', 'TOOL_CALL', 'PERMISSION_REQUEST',
                    'USAGE', 'COMPLETED', 'ERROR']


@dataclass(frozen=True)
class Capabilities:
    supports_resume: bool = False
    supports_live_permission: bool = False
    supports_retry_approval: bool = False
    supports_pretool_hook: bool = False
    supports_usage_stream: bool = False
    supports_steer: bool = False  # interrupt, then resume
    approval_scope: ApprovalScope = 'none'

    def __post_init__(self):
        if self.approval_scope not in get_args(ApprovalScope):
            raise ValueError('Invalid approval scope')
        for name, value in vars(self).items():
            if name.startswith('supports_') and not isinstance(value, bool):
                raise TypeError(f'{name} must be a boolean')


@dataclass
class Event:
    type: EventType
    data: dict = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def __post_init__(self):
        if self.type not in get_args(EventType):
            raise ValueError('Invalid event type')
        if not isinstance(self.data, dict) or not isinstance(self.ts, str):
            raise TypeError('Expected a dictionary and a timestamp string')


class ProviderAdapter(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @property
    @abstractmethod
    def capabilities(self) -> Capabilities:
        ...

    @abstractmethod
    def build_launch_cmd(self, prompt: str, **options) -> list[str]:
        ...

    @abstractmethod
    def build_resume_cmd(self, session_id: str, prompt: str, **options) -> list[str]:
        ...

    @abstractmethod
    def parse_line(self, line: str) -> list[Event]:
        ...

    @abstractmethod
    def format_permission_response(self, req_id: str, decision: str,
                                   updated_input: Optional[dict] = None) -> Optional[str]:
        ...
