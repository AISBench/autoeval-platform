"""Associate LiteLLM completion callbacks with the active Harbor trial."""

import hashlib
import json
import os
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

if __package__:
    from .answer_quality import reply, response_key
else:
    from answer_quality import reply, response_key

current_trial = ContextVar("autoeval_trial", default=None)


def record_completion(journal, trial, call_id, response, finished):
    if not trial or not call_id or not isinstance(response, dict):
        return
    choices = response.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return
    choice = choices[0]
    message = choice.get("message") or {}
    row = reply(
        {
            "message": message.get("content"),
            "tool_calls": message.get("tool_calls"),
            "finish_reason": choice.get("finish_reason"),
            "usage": response.get("usage"),
        }
    )
    if key := response_key(response.get("id")):
        row["response_key"] = key
    stamp = finished if isinstance(finished, datetime) else datetime.now(UTC)
    data = {"trial": trial, "reply": {**row, "observed_at": stamp.isoformat()}}
    directory = journal.parent / "reply-observations"
    directory.mkdir(exist_ok=True, mode=0o700)
    identity = hashlib.sha256(json.dumps([trial, str(call_id)]).encode()).hexdigest()
    temp = directory / (uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, directory / identity)
    finally:
        temp.unlink(missing_ok=True)


def install_callback(journal):
    try:
        import litellm
        from litellm.integrations.custom_logger import CustomLogger
    except ImportError:
        return

    # The synchronous SDK can dispatch its completion callback on a separate thread.
    pending = {}

    class Capture(CustomLogger):
        def log_pre_api_call(self, model, messages, kwargs):
            call = kwargs.get("litellm_call_id")
            if call and current_trial.get():
                pending[call] = current_trial.get()

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):
            pending.pop(kwargs.get("litellm_call_id"), None)

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            self.log_failure_event(kwargs, response_obj, start_time, end_time)

        def log_success_event(self, kwargs, response_obj, start_time, end_time):
            trial = pending.pop(kwargs.get("litellm_call_id"), None) or current_trial.get()
            if trial:
                response = (
                    response_obj.model_dump()
                    if hasattr(response_obj, "model_dump")
                    else response_obj
                )
                if isinstance(response, dict):
                    record_completion(
                        journal,
                        trial,
                        kwargs.get("litellm_call_id") or response.get("id"),
                        response,
                        end_time,
                    )

        async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
            self.log_success_event(kwargs, response_obj, start_time, end_time)

    litellm.callbacks.append(Capture())
