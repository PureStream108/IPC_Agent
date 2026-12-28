from asyncio import Future
from collections.abc import Callable

class SdkError(Exception): ...
class PySession:
    @property
    def id(self) -> str: ...
    def history(self, after: int, limit: int) -> Future[str]: ...
    def send(
        self,
        text: str,
        callback: Callable[[str], None] | None,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> Future[str]: ...
    def send_json(
        self,
        text: str,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> Future[str]: ...
    def send_tools(
        self,
        text: str,
        tools: str,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> Future[str]: ...
    def run_tools(
        self,
        text: str,
        tools: str,
        executor: object,
        max_steps: int = 16,
        max_parallel_tools: int = 4,
        repeated_batch_limit: int = 8,
        timeout_seconds: int | None = None,
        max_output_tokens: int | None = None,
        system: str | None = None,
    ) -> Future[str]: ...

class PyClient:
    def session(self, id: str | None) -> Future[PySession]: ...
    def close(self) -> Future[None]: ...
    def shadow_work_item(self, item: str) -> Future[None]: ...
    def shadow_observation(
        self, scope_id: str, observation_id: str, kind: str, payload: str
    ) -> Future[None]: ...
    def shadow_judgment(
        self, scope_id: str, item_key: str, verdict: str, reason: str
    ) -> Future[None]: ...
    def work_items(self, scope_id: str) -> Future[str]: ...
    def plan_tick(self, scope_id: str, active: int, capacity: int) -> Future[str]: ...

def turn_wire(
    protocol: str,
    model: str,
    endpoint: str,
    key: str,
    messages: str,
    tools: str,
    system: str | None = None,
    callback: object | None = None,
    timeout_seconds: int | None = None,
    max_output_tokens: int | None = None,
    headers: str | None = None,
    reasoning_effort: str | None = None,
) -> Future[str]: ...
def run_loop(
    protocol: str,
    model: str,
    endpoint: str,
    key: str,
    messages: str,
    tools: str,
    executor: object,
    callback: object | None = None,
    max_steps: int = 16,
    max_parallel_tools: int = 4,
    repeated_batch_limit: int = 8,
    timeout_seconds: int | None = None,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> Future[str]: ...
def connect(
    url: str,
    protocol: str,
    model: str,
    endpoint: str,
    key: str,
    limit: int,
    timeout_seconds: int | None = None,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> Future[PyClient]: ...
def estimate_text_tokens(text: str) -> int: ...
def parse_json_object(text: str) -> str: ...
def message_json(role: str, content: str) -> str: ...
