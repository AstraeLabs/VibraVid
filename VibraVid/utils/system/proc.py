# 26.08.26

import logging
import subprocess

logger = logging.getLogger(__name__)


def format_argv(cmd) -> str:
    """Render an argv list (or a ready string) as a single shell-ish line."""
    if isinstance(cmd, (str, bytes)):
        return cmd.decode() if isinstance(cmd, bytes) else cmd
    return " ".join(str(part) for part in cmd)


def log_command(cmd, description: str = "", *, level: int = logging.INFO, log: logging.Logger | None = None) -> None:
    """Emit a single, uniformly formatted line for an external command."""
    line = format_argv(cmd)
    prefix = f"{description}: " if description else "Running: "
    (log or logger).log(level, "%s%s", prefix, line)


def run_logged(cmd, description: str = "", *, level: int = logging.INFO, log: logging.Logger | None = None, **run_kwargs):
    """``subprocess.run(cmd, **run_kwargs)`` preceded by a uniform log line."""
    log_command(cmd, description, level=level, log=log)
    return subprocess.run(cmd, **run_kwargs)


def terminate_process(process: subprocess.Popen, timeout: float = 2.0) -> None:
    """Stop *process* if it still runs: terminate, then kill when it has not exited after *timeout* seconds."""
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=timeout)
            except Exception:
                process.kill()
    except Exception as exc:
        logger.error(f"Failed to terminate process: {exc}")
