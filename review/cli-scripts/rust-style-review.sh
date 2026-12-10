#!/usr/bin/env bash
# 隔离审查 Rust 风格；Python 入口每次先核对 GitHub main 规范并更新缓存。
set -euo pipefail

script_path="$(readlink -f -- "${BASH_SOURCE[0]}")"
script_dir="$(dirname -- "${script_path}")"
exec python3 "${script_dir}/rust_style_review.py" "$@"
