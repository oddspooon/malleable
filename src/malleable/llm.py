"""Where the language model comes from. A model is a function: (system, message) -> reply. Pass your own to Store(model=...), or name one:

    anthropic                    Claude, with ANTHROPIC_API_KEY. anthropic:MODEL picks another model
    openai:MODEL                 OpenAI, with OPENAI_API_KEY
    local:MODEL                  any server that speaks OpenAI's chat API, such as Ollama, at MALLEABLE_LOCAL_URL
    command:PROGRAM ARGS         any program that reads the prompt from standard input and prints the reply
"""
from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Callable
from types import ModuleType

from .errors import ModelError
from .gate import Complete

CLAUDE = "claude-opus-5-6"
LOCAL_URL = "http://localhost:11434/v1"
MAX_TOKENS = 8000
SECONDS = 180


def from_name(name: str) -> Complete:
    provider, _, rest = name.partition(":")
    if provider not in PROVIDERS:
        raise ModelError(f"unknown model {name!r}. Use anthropic, openai:MODEL, local:MODEL or command:PROGRAM")
    if provider != "anthropic" and not rest.strip():
        raise ModelError(f"{provider} needs more: {provider}:{'PROGRAM' if provider == 'command' else 'MODEL'}")
    return PROVIDERS[provider](rest.strip())


def from_env() -> Complete | None:
    """The model MALLEABLE_LLM names, or None when it is not set. A key alone switches nothing on."""
    name = os.environ.get("MALLEABLE_LLM", "").strip()
    return from_name(name) if name else None


def package(name: str) -> ModuleType:
    try:
        return __import__(name)
    except ImportError as e:
        raise ModelError(f"the package {name} is not installed. From the folder of the malleable source, run: pip install '.[{name}]'") from e


def anthropic(model: str) -> Complete:
    sdk = package("anthropic")

    def complete(system: str, message: str) -> str:
        try:
            reply = sdk.Anthropic(timeout=SECONDS).messages.create(model=model or CLAUDE, max_tokens=MAX_TOKENS, system=system,
                                                                   messages=[{"role": "user", "content": message}])
        except sdk.AnthropicError as e:
            raise ModelError(f"Anthropic: {e}") from e
        if reply.stop_reason != "end_turn":
            raise ModelError(f"Anthropic: the reply stopped early ({reply.stop_reason})")
        return "".join(block.text for block in reply.content if block.type == "text")
    return complete


def openai(model: str) -> Complete:
    sdk = package("openai")

    def complete(system: str, message: str) -> str:
        try:
            reply = sdk.OpenAI(timeout=SECONDS).responses.create(model=model, instructions=system, input=message, max_output_tokens=MAX_TOKENS)
        except sdk.OpenAIError as e:
            raise ModelError(f"OpenAI: {e}") from e
        if reply.status != "completed":
            raise ModelError(f"OpenAI: the reply is {reply.status}")
        return str(reply.output_text)
    return complete


def local(model: str) -> Complete:
    sdk = package("openai")
    url = os.environ.get("MALLEABLE_LOCAL_URL", LOCAL_URL)

    def complete(system: str, message: str) -> str:
        try:
            client = sdk.OpenAI(base_url=url, api_key=os.environ.get("MALLEABLE_LOCAL_KEY", "none"), timeout=SECONDS)
            reply = client.chat.completions.create(model=model, messages=[{"role": "system", "content": system}, {"role": "user", "content": message}])
        except sdk.OpenAIError as e:
            raise ModelError(f"the server at MALLEABLE_LOCAL_URL: {e}") from e
        return reply.choices[0].message.content or ""
    return complete


def command(line: str) -> Complete:
    try:
        words = shlex.split(line)
    except ValueError as e:
        raise ModelError(f"cannot read the command: {e}") from e

    def complete(system: str, message: str) -> str:
        try:
            run = subprocess.run(words, input=f"{system}\n\n{message}", capture_output=True, text=True, timeout=SECONDS)
        except (OSError, UnicodeError) as e:
            raise ModelError(f"cannot run {words[0]}: {e}") from e
        except subprocess.TimeoutExpired as e:
            raise ModelError(f"{words[0]} gave no answer in {SECONDS} seconds") from e
        if run.returncode:
            raise ModelError(f"{words[0]} failed: {(run.stderr or run.stdout).strip()[-300:]}")
        return run.stdout
    return complete


PROVIDERS: dict[str, Callable[[str], Complete]] = {"anthropic": anthropic, "openai": openai, "local": local, "command": command}
