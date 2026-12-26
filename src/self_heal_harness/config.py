"""Zero-dependency configuration loader (JSON and a clean YAML subset) for harness.yaml."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

from self_heal_harness.models import HarnessConfig


def _strip_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val == "":
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except json.JSONDecodeError:
                return val[1:-1]
        return val[1:-1].replace("''", "'")
    lower = val.lower()
    if lower in ("true", "yes"):
        return True
    if lower in ("false", "no"):
        return False
    if lower in ("null", "none", "~"):
        return None
    if val.startswith("[") or val.startswith("{"):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            pass
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            if not inner:
                return []
            return [_parse_scalar(part) for part in _split_inline_items(inner)]
        if val.startswith("{") and val.endswith("}"):
            inner = val[1:-1].strip()
            if not inner:
                return {}
            out: Dict[str, Any] = {}
            for pair in _split_inline_items(inner):
                if ":" in pair:
                    k, v = pair.split(":", 1)
                    out[str(_parse_scalar(k))] = _parse_scalar(v)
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


def _split_inline_items(text: str) -> List[str]:
    items: List[str] = []
    buf: List[str] = []
    depth = 0
    in_single = False
    in_double = False
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                items.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if buf:
        items.append("".join(buf).strip())
    return items


def parse_simple_yaml(text: str) -> Any:
    """Parse JSON or standard indentation-based YAML without PyYAML.

    Supports mappings, sequences, nested combinations, inline lists/dicts,
    quoted strings, booleans, ints, floats, null, and comments.
    """
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(stripped)

    tokens: List[Tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_inline_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        tokens.append((indent, cleaned.lstrip(" ")))

    if not tokens:
        return {}

    def parse_block(index: int, min_indent: int) -> Tuple[Any, int]:
        if index >= len(tokens):
            return {}, index
        indent, content = tokens[index]
        if content.startswith("- ") or content == "-":
            return parse_list(index, indent)
        return parse_dict(index, indent)

    def parse_list(index: int, list_indent: int) -> Tuple[List[Any], int]:
        items: List[Any] = []
        while index < len(tokens):
            indent, content = tokens[index]
            if indent < list_indent:
                break
            if indent > list_indent:
                break
            if not (content.startswith("- ") or content == "-"):
                break
            rest = content[2:].strip() if content.startswith("- ") else ""
            index += 1
            if not rest:
                if index < len(tokens) and tokens[index][0] > list_indent:
                    val, index = parse_block(index, tokens[index][0])
                    items.append(val)
                else:
                    items.append(None)
                continue

            # Inline mapping item inside list, e.g. `- id: unit-tests`
            key_split = _split_mapping_line(rest)
            if key_split is not None:
                key, val_part = key_split
                obj: Dict[str, Any] = {}
                if val_part == "":
                    if index < len(tokens) and tokens[index][0] > list_indent:
                        nested_val, index = parse_block(index, tokens[index][0])
                        obj[key] = nested_val
                    else:
                        obj[key] = None
                else:
                    obj[key] = _parse_scalar(val_part)
                # Parse continuation fields indented deeper than `-`
                item_indent = list_indent + 2
                while index < len(tokens) and tokens[index][0] >= item_indent:
                    sub_indent, sub_content = tokens[index]
                    if sub_indent < item_indent:
                        break
                    sub_split = _split_mapping_line(sub_content)
                    if sub_split is None:
                        break
                    sub_k, sub_v = sub_split
                    index += 1
                    if sub_v == "":
                        if index < len(tokens) and tokens[index][0] > sub_indent:
                            nested_val, index = parse_block(index, tokens[index][0])
                            obj[sub_k] = nested_val
                        else:
                            obj[sub_k] = None
                    else:
                        obj[sub_k] = _parse_scalar(sub_v)
                items.append(obj)
            else:
                items.append(_parse_scalar(rest))
        return items, index

    def parse_dict(index: int, dict_indent: int) -> Tuple[Dict[str, Any], int]:
        mapping: Dict[str, Any] = {}
        while index < len(tokens):
            indent, content = tokens[index]
            if indent < dict_indent:
                break
            if indent > dict_indent:
                break
            split = _split_mapping_line(content)
            if split is None:
                break
            key, val_part = split
            index += 1
            if val_part == "":
                if index < len(tokens) and tokens[index][0] > dict_indent:
                    nested_val, index = parse_block(index, tokens[index][0])
                    mapping[key] = nested_val
                else:
                    mapping[key] = {}
            else:
                mapping[key] = _parse_scalar(val_part)
        return mapping, index

    result, _ = parse_block(0, tokens[0][0])
    return result


def _split_mapping_line(content: str) -> Union[Tuple[str, str], None]:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                key = str(_parse_scalar(content[:idx].strip()))
                val = content[idx + 1 :].strip()
                return key, val
    return None


def load_config(path: Union[str, Path]) -> HarnessConfig:
    """Load HarnessConfig from a .yaml, .yml, or .json file."""
    cfg_path = Path(path)
    text = cfg_path.read_text(encoding="utf-8")
    if cfg_path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = parse_simple_yaml(text)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping at root of config file: {cfg_path}")
    return HarnessConfig.from_dict(data)


DEFAULT_YAML_TEMPLATE = """# Agentic Self-Heal Harness configuration
project_name: my-service
state_dir: .self-heal
worktree_dir: .self-heal/worktrees
base_ref: HEAD
adapter: demo
keep_worktree_for_review: true
commit_verified_fix: true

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
