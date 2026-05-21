#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
skill_src="$repo_root/skills/apple-mail-source"
opencode_instruction_src="$repo_root/instructions/opencode/apple-mail-source.md"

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
    python3 - "$config_path" "$opencode_instruction_target" <<'PY'
import json
import sys
from pathlib import Path

config_path = Path(sys.argv[1])
instruction = sys.argv[2]
data = json.loads(config_path.read_text())
instructions = data.setdefault("instructions", [])
if instruction not in instructions:
    instructions.append(instruction)
    config_path.write_text(json.dumps(data, indent=2) + "\n")
    print(f"updated config: {config_path}")
else:
    print(f"config already contains instruction: {config_path}")
PY
  fi
fi

echo "done"

