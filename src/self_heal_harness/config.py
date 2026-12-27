"""Strict configuration loader for harness.yaml / harness.json.

Uses optional PyYAML (`yaml.safe_load`) when installed, falling back cleanly to a
strict zero-dependency built-in YAML subset parser that rejects unsupported syntax
with exact line numbers instead of silently dropping configuration sections.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from self_heal_harness.models import HarnessConfig

_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*$")


class ConfigParseError(ValueError):
    """Raised when a YAML or JSON configuration file cannot be parsed unambiguously."""

    def __init__(self, message: str, *, line_number: Optional[int] = None) -> None:
        super().__init__(message)
        self.line_number = line_number


def _strip_inline_comment(line: str, line_no: int) -> str:
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    length = len(line)
    while idx < length:
        ch = line[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if ch == "\\" and in_double:
            escaped = True
            idx += 1
            continue
        if ch == "'" and not in_double:
            if in_single and idx + 1 < length and line[idx + 1] == "'":
                idx += 2
                continue
            in_single = not in_single
            idx += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            idx += 1
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
        idx += 1
    if in_single or in_double:
        raise ConfigParseError(
            f"Line {line_no}: Unterminated quoted string.",
            line_number=line_no,
        )
    return line.rstrip()


def _check_balanced_flow(val: str, line_no: int) -> None:
    """Verify inline [...] / {...} closes on the same line (multiline flow is rejected)."""
    in_single = False
    in_double = False
    escaped = False
    stack: List[str] = []
    pairs = {"[": "]", "{": "}"}
    idx = 0
    length = len(val)
    while idx < length:
        ch = val[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if ch == "\\" and in_double:
            escaped = True
            idx += 1
            continue
        if ch == "'" and not in_double:
            if in_single and idx + 1 < length and val[idx + 1] == "'":
                idx += 2
                continue
            in_single = not in_single
            idx += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            idx += 1
            continue
        if not in_single and not in_double:
            if ch in "[{":
                stack.append(pairs[ch])
            elif ch in "]}":
                if not stack or stack[-1] != ch:
                    raise ConfigParseError(
                        f"Line {line_no}: Mismatched closing delimiter {ch!r} in flow collection.",
                        line_number=line_no,
                    )
                stack.pop()
        idx += 1
    if stack:
        raise ConfigParseError(
            f"Line {line_no}: Multiline or unclosed flow collection is not supported by the built-in YAML subset; "
            "write it on a single line, use block syntax, or install optional PyYAML.",
            line_number=line_no,
        )


def _split_inline_items(text: str, line_no: int) -> List[str]:
    items: List[str] = []
    buf: List[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if escaped:
            buf.append(ch)
            escaped = False
            idx += 1
            continue
        if ch == "\\" and in_double:
            buf.append(ch)
            escaped = True
            idx += 1
            continue
        if ch == "'" and not in_double:
            if in_single and idx + 1 < length and text[idx + 1] == "'":
                buf.append("''")
                idx += 2
                continue
            in_single = not in_single
            buf.append(ch)
            idx += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            idx += 1
            continue
        if not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth < 0:
                    raise ConfigParseError(
                        f"Line {line_no}: Unexpected closing delimiter {ch!r} in inline collection.",
                        line_number=line_no,
                    )
            elif ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
                idx += 1
                continue
        buf.append(ch)
        idx += 1
    if buf:
        tail = "".join(buf).strip()
        if tail:
            items.append(tail)
    return items


def _parse_scalar(raw: str, line_no: int = 1) -> Any:
    val = raw.strip()
    if val == "":
        return ""
    if _BLOCK_SCALAR_RE.match(val):
        raise ConfigParseError(
            f"Line {line_no}: Block scalar indicator {val!r} is not supported by the built-in YAML subset; "
            "use a quoted string or install optional PyYAML.",
            line_number=line_no,
        )
    if val.startswith('"'):
        if len(val) < 2 or not val.endswith('"'):
            raise ConfigParseError(f"Line {line_no}: Unterminated double-quoted string.", line_number=line_no)
        try:
            return json.loads(val)
        except json.JSONDecodeError as exc:
            raise ConfigParseError(
                f"Line {line_no}: Invalid double-quoted string escape: {exc.msg}",
                line_number=line_no,
            ) from exc
    if val.startswith("'"):
        if len(val) < 2 or not val.endswith("'"):
            raise ConfigParseError(f"Line {line_no}: Unterminated single-quoted string.", line_number=line_no)
        return val[1:-1].replace("''", "'")

    lower = val.lower()
    if lower in ("true", "yes"):
        return True
    if lower in ("false", "no"):
        return False
    if lower in ("null", "none", "~"):
        return None
    if val.startswith("[") or val.startswith("{"):
        _check_balanced_flow(val, line_no)
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            pass
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            if not inner:
                return []
            return [_parse_scalar(part, line_no) for part in _split_inline_items(inner, line_no)]
        if val.startswith("{") and val.endswith("}"):
            inner = val[1:-1].strip()
            if not inner:
                return {}
            out: Dict[str, Any] = {}
            for pair in _split_inline_items(inner, line_no):
                split = _split_mapping_line(pair, line_no)
                if split is None:
                    raise ConfigParseError(
                        f"Line {line_no}: Invalid inline mapping entry {pair!r}.",
                        line_number=line_no,
                    )
                k, v = split
                out[k] = _parse_scalar(v, line_no)
            return out
    try:
        if val.startswith(("0x", "0X")):
            return int(val, 16)
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _split_mapping_line(
    content: str,
    line_no: int = 1,
    *,
    in_sequence_item: bool = False,
) -> Optional[Tuple[str, str]]:
    """Split `key: value` outside quotes and flow brackets.

    When `in_sequence_item=True`, quoted scalars or flow collections are never treated as
    mappings, and unquoted scalars whose left side contains spaces/symbols that cannot form
    a plain config identifier are treated as plain strings unless structured as a mapping.
    """
    stripped = content.strip()
    if not stripped:
        return None
    if stripped.startswith(("[", "{")):
        return None

    in_single = False
    in_double = False
    escaped = False
    depth = 0
    idx = 0
    length = len(content)
    while idx < length:
        ch = content[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if ch == "\\" and in_double:
            escaped = True
            idx += 1
            continue
        if ch == "'" and not in_double:
            if in_single and idx + 1 < length and content[idx + 1] == "'":
                idx += 2
                continue
            in_single = not in_single
            idx += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            idx += 1
            continue
        if not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if idx + 1 == length or content[idx + 1].isspace():
                    raw_key = content[:idx].strip()
                    if not raw_key:
                        return None
                    if in_sequence_item and not (
                        raw_key.startswith(('"', "'"))
                        or re.fullmatch(r"[A-Za-z0-9_.-]+", raw_key)
                    ):
                        # Plain string inside a list containing `: ` (e.g. `- Error: failed to connect`)
                        return None
                    key = str(_parse_scalar(raw_key, line_no))
                    val = content[idx + 1 :].strip()
                    return key, val
        idx += 1
    return None


def parse_simple_yaml(text: str) -> Any:
    """Strictly parse JSON or the supported YAML subset without external dependencies.

    Supports:
      - Optional leading `---` and trailing `...` document markers
      - Nested mappings, sequences, same-indent sequences under mapping keys
      - Single-line inline lists/dicts, escaped quoted strings, plain list strings with `: `
      - Booleans, ints, floats, null, comments

    Raises `ConfigParseError` with exact line numbers on unsupported constructs
    (`|`/`>` block scalars, Tab indentation, multiline flow collections, or trailing
    unconsumed lines) rather than silently dropping configuration.
    """
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ConfigParseError(
                f"Line {exc.lineno}: Invalid JSON configuration: {exc.msg}",
                line_number=exc.lineno,
            ) from exc

    tokens: List[Tuple[int, int, str]] = []
    seen_doc_start = False
    seen_doc_end = False

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line_no_cr = raw_line.rstrip("\r")
        leading_len = len(line_no_cr) - len(line_no_cr.lstrip(" \t"))
        leading_ws = line_no_cr[:leading_len]
        rest_after_ws = line_no_cr[leading_len:]

        if not rest_after_ws or rest_after_ws.startswith("#"):
            continue
        if "\t" in leading_ws:
            raise ConfigParseError(
                f"Line {line_no}: Tab indentation is not allowed in YAML; replace tabs with spaces.",
                line_number=line_no,
            )

        cleaned = _strip_inline_comment(line_no_cr, line_no)
        if not cleaned.strip():
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))
        content = cleaned.lstrip(" ")

        if indent == 0 and content == "---":
            if tokens or seen_doc_start:
                raise ConfigParseError(
                    f"Line {line_no}: Multi-document YAML streams ('---') are not supported by the built-in parser.",
                    line_number=line_no,
                )
            seen_doc_start = True
            continue
        if indent == 0 and content == "...":
            seen_doc_end = True
            continue
        if seen_doc_end:
            raise ConfigParseError(
                f"Line {line_no}: Unexpected content after YAML document end marker ('...').",
                line_number=line_no,
            )

        tokens.append((line_no, indent, content))

    if not tokens:
        return {}

    def _is_seq_token(content: str) -> bool:
        return content.startswith("- ") or content == "-"

    def parse_block(index: int, expected_indent: int) -> Tuple[Any, int]:
        if index >= len(tokens):
            return {}, index
        _, indent, content = tokens[index]
        if _is_seq_token(content):
            return parse_list(index, indent)
        return parse_dict(index, indent)

    def parse_nested_value(index: int, parent_indent: int, *, default_empty: Any) -> Tuple[Any, int]:
        if index >= len(tokens):
            return default_empty, index
        _, next_indent, next_content = tokens[index]
        if next_indent > parent_indent:
            return parse_block(index, next_indent)
        if next_indent == parent_indent and _is_seq_token(next_content):
            return parse_list(index, next_indent)
        return default_empty, index

    def parse_list(index: int, list_indent: int) -> Tuple[List[Any], int]:
        items: List[Any] = []
        while index < len(tokens):
            line_no, indent, content = tokens[index]
            if indent < list_indent:
                break
            if indent > list_indent:
                raise ConfigParseError(
                    f"Line {line_no}: Unexpected indentation ({indent} > {list_indent}) inside sequence near {content!r}.",
                    line_number=line_no,
                )
            if not _is_seq_token(content):
                break

            rest = content[2:].strip() if content.startswith("- ") else ""
            index += 1
            if not rest:
                if index < len(tokens) and tokens[index][1] > list_indent:
                    val, index = parse_block(index, tokens[index][1])
                    items.append(val)
                else:
                    items.append(None)
                continue

            if _BLOCK_SCALAR_RE.match(rest):
                raise ConfigParseError(
                    f"Line {line_no}: Block scalar indicator {rest!r} is not supported by the built-in YAML subset; "
                    "use a quoted string or install optional PyYAML.",
                    line_number=line_no,
                )

            key_split = _split_mapping_line(rest, line_no, in_sequence_item=True)
            if key_split is not None:
                key, val_part = key_split
                obj: Dict[str, Any] = {}
                if val_part == "":
                    nested_val, index = parse_nested_value(index, list_indent + 2, default_empty=None)
                    obj[key] = nested_val
                else:
                    obj[key] = _parse_scalar(val_part, line_no)

                item_indent = list_indent + 2
                while index < len(tokens) and tokens[index][1] >= item_indent:
                    sub_line_no, sub_indent, sub_content = tokens[index]
                    if sub_indent != item_indent:
                        raise ConfigParseError(
                            f"Line {sub_line_no}: Misaligned indentation ({sub_indent}, expected {item_indent}) "
                            f"inside sequence mapping near {sub_content!r}.",
                            line_number=sub_line_no,
                        )
                    sub_split = _split_mapping_line(sub_content, sub_line_no)
                    if sub_split is None:
                        raise ConfigParseError(
                            f"Line {sub_line_no}: Expected 'key: value' mapping entry near {sub_content!r}.",
                            line_number=sub_line_no,
                        )
                    sub_k, sub_v = sub_split
                    index += 1
                    if sub_v == "":
                        nested_val, index = parse_nested_value(index, sub_indent, default_empty=None)
                        obj[sub_k] = nested_val
                    else:
                        obj[sub_k] = _parse_scalar(sub_v, sub_line_no)
                items.append(obj)
            else:
                items.append(_parse_scalar(rest, line_no))
        return items, index

    def parse_dict(index: int, dict_indent: int) -> Tuple[Dict[str, Any], int]:
        mapping: Dict[str, Any] = {}
        while index < len(tokens):
            line_no, indent, content = tokens[index]
            if indent < dict_indent:
                break
            if indent > dict_indent:
                raise ConfigParseError(
                    f"Line {line_no}: Unexpected indentation ({indent} > {dict_indent}) near {content!r}.",
                    line_number=line_no,
                )
            split = _split_mapping_line(content, line_no)
            if split is None:
                raise ConfigParseError(
                    f"Line {line_no}: Expected 'key: value' mapping entry near {content!r}.",
                    line_number=line_no,
                )
            key, val_part = split
            index += 1
            if val_part == "":
                nested_val, index = parse_nested_value(index, dict_indent, default_empty={})
                mapping[key] = nested_val
            else:
                mapping[key] = _parse_scalar(val_part, line_no)
        return mapping, index

    result, final_index = parse_block(0, tokens[0][1])
    if final_index != len(tokens):
        bad_line, bad_indent, bad_content = tokens[final_index]
        raise ConfigParseError(
            f"Line {bad_line}: Unconsumed trailing YAML syntax at indent {bad_indent}: {bad_content!r}.",
            line_number=bad_line,
        )
    return result


def parse_yaml(text: str) -> Any:
    """Parse YAML using optional PyYAML if available, otherwise fall back to `parse_simple_yaml`."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return parse_simple_yaml(text)

    try:
        loaded = yaml.safe_load(text)
    except Exception as exc:
        mark = getattr(exc, "problem_mark", None)
        line_no = (mark.line + 1) if mark is not None else None
        prefix = f"Line {line_no}: " if line_no is not None else ""
        raise ConfigParseError(f"{prefix}YAML parse error: {exc}", line_number=line_no) from exc
    return {} if loaded is None else loaded


def load_config(path: Union[str, Path]) -> HarnessConfig:
    """Load HarnessConfig from a .yaml, .yml, or .json file."""
    cfg_path = Path(path)
    text = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigParseError(
                f"Line {exc.lineno}: Invalid JSON in {cfg_path.name}: {exc.msg}",
                line_number=exc.lineno,
            ) from exc
    else:
        data = parse_yaml(text)
    if not isinstance(data, dict):
        raise ConfigParseError(f"Expected mapping at root of config file: {cfg_path}")
    return HarnessConfig.from_dict(data)


DEFAULT_YAML_TEMPLATE = """# Agentic Self-Heal Harness configuration
project_name: my-service
state_dir: .self-heal
worktree_dir: .self-heal/worktrees
base_ref: HEAD
adapter: demo
keep_worktree_for_review: true
commit_verified_fix: true
allow_dirty: false
reverify_all_required: true

worktree_bootstrap:
  symlink_paths: []
  setup_commands: []

guardrails:
  max_files: 6
  max_changed_lines: 400
  max_net_assertion_removals: 2

circuit_breaker:
  max_attempts_per_fingerprint: 2
  cooldown_seconds: 30
  max_total_dispatches: 10
  budget_window_seconds: 86400
  escalate_on_post_fix_recurrence: true
  recurrence_escalation_threshold: 3

checks:
  - id: unit-tests
    kind: shell
    name: Unit Test Suite
    timeout_seconds: 60
    params:
      command: ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]
"""


def init_workspace_config(target_dir: Union[str, Path], project_name: str = "") -> Path:
    """Create starter harness.yaml and .self-heal directory inside target_dir."""
    root = Path(target_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".self-heal").mkdir(parents=True, exist_ok=True)
    cfg_path = root / "harness.yaml"
    name = project_name.strip() or root.name or "my-service"
    content = DEFAULT_YAML_TEMPLATE.replace("project_name: my-service", f"project_name: {name}", 1)
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path
