from __future__ import annotations

import os
import subprocess
import sysconfig
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ScafTemplateError

if TYPE_CHECKING:
    from .copier_compat import DeferredTask


def run_parent_tasks(tasks: Sequence[DeferredTask], staging_root: Path) -> None:
    for task in tasks:
        env = os.environ.copy()
        scripts = sysconfig.get_path("scripts")
        path = env.get("PATH", os.defpath)
        env.update(PATH=os.pathsep.join(filter(None, (scripts, path))), STAGE="task")
        env.update(task.extra_env)
        command = task.command
        options = {"cwd": staging_root, "env": env}
        try:
            if isinstance(command, str):
                # Spec §12.3: a parent string task is a trusted shell command by design.
                result = subprocess.run(command, shell=True, **options)  # nosec B602
            else:
                if not command:
                    raise ValueError("empty argument list")
                result = subprocess.run(list(command), shell=False, **options)
        except (OSError, ValueError) as error:
            raise ScafTemplateError(
                f"Parent task {command!r} could not start: {error}"
            ) from error
        if result.returncode:
            detail = (
                f"signal {-result.returncode}"
                if result.returncode < 0
                else f"exit status {result.returncode}"
            )
            raise ScafTemplateError(f"Parent task {command!r} failed: {detail}.")
