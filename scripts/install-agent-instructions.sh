#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
skill_src="$repo_root/skills/apple-mail-source"
opencode_instruction_src="$repo_root/instructions/opencode/apple-mail-source.md"
tw_mail_mcp_bin="$(command -v tw-mail-mcp || true)"
if [[ -z "$tw_mail_mcp_bin" ]]; then
  tw_mail_mcp_bin="$(python3 - <<'PY'
import site
import sysconfig
from pathlib import Path

for scripts_dir in (
    sysconfig.get_path("scripts"),
    sysconfig.get_path("scripts", scheme="posix_user"),
    str(Path(site.USER_BASE) / "bin"),
):
    candidate = Path(scripts_dir) / "tw-mail-mcp"
    if candidate.exists():
        print(candidate)
        break
else:
    print("")
PY
)"
fi

install_skill_dir() {
  local target_root="$1"
  local target="$target_root/apple-mail-source"
  mkdir -p "$target_root"
  rm -rf "$target"
  cp -R "$skill_src" "$target"
  echo "installed skill: $target"
}

install_skill_dir "$HOME/.codex/skills"
install_skill_dir "$HOME/.claude/skills"
install_skill_dir "$HOME/.pi/agent/skills"

opencode_dir="$HOME/.config/opencode"
if [[ -d "$opencode_dir" ]]; then
  mkdir -p "$opencode_dir/instructions"
  opencode_instruction_target="$opencode_dir/instructions/apple-mail-source.md"
  cp "$opencode_instruction_src" "$opencode_instruction_target"
  echo "installed instruction: $opencode_instruction_target"

  config_path="$opencode_dir/opencode.json"
  if [[ -f "$config_path" ]]; then
    python3 - "$config_path" "$opencode_instruction_target" "$tw_mail_mcp_bin" <<'PY'
import json
import sys
from pathlib import Path

config_path = Path(sys.argv[1])
instruction = sys.argv[2]
mcp_command = sys.argv[3]
data = json.loads(config_path.read_text())
instructions = data.setdefault("instructions", [])
if instruction not in instructions:
    instructions.append(instruction)
    changed = True
else:
    changed = False
    print(f"config already contains instruction: {config_path}")
if mcp_command:
    mcp = data.setdefault("mcp", {})
    existing = mcp.get("tw-mail")
    desired = {"type": "local", "command": [mcp_command], "enabled": True}
    if existing != desired:
        mcp["tw-mail"] = desired
        changed = True
if changed:
    config_path.write_text(json.dumps(data, indent=2) + "\n")
    print(f"updated config: {config_path}")
PY
  fi
fi

if [[ -n "$tw_mail_mcp_bin" ]]; then
  if command -v codex >/dev/null 2>&1; then
    codex mcp remove tw-mail >/dev/null 2>&1 || true
    codex mcp add tw-mail -- "$tw_mail_mcp_bin" >/dev/null 2>&1 && echo "installed Codex MCP: tw-mail"
  fi

  if command -v claude >/dev/null 2>&1; then
    claude mcp remove tw-mail >/dev/null 2>&1 || true
    claude mcp add --scope user tw-mail -- "$tw_mail_mcp_bin" >/dev/null 2>&1 && echo "installed Claude Code MCP: tw-mail"
  fi
else
  echo "warning: tw-mail-mcp not found on PATH; install the package before MCP auto-configuration"
fi

echo "done"
