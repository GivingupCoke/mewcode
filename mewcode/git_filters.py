"""Per-command Git overrides; never edit a repository's filter configuration."""

from __future__ import annotations

FILTER_CONFIG_QUERY = (
    "config", "--null", "--name-only", "--get-regexp",
    r"^filter\..*\.(process|clean|smudge|required)$",
)


def disabled_filter_args(config_keys: str) -> list[str]:
    names = set()
    for key in config_keys.split("\0"):
        if key.startswith("filter."):
            name, separator, _ = key[len("filter."):].rpartition(".")
            if separator and name:
                names.add(name)
    args: list[str] = []
    for name in sorted(names):
        for field, value in (("process", ""), ("clean", ""), ("smudge", ""), ("required", "false")):
            args.extend(("-c", f"filter.{name}.{field}={value}"))
    return args
