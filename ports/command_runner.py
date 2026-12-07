"""Outbound command port used by backup and retention adapters."""
from collections.abc import Callable
import subprocess

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]

__all__ = ["CommandRunner"]
