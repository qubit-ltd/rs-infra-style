"""Discover every project-owned Rust source without dependency resolution."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import subprocess


def rust_files(repo: Path, *, scope: Path | None = None) -> list[str]:
    """Include tracked and nonignored untracked files, including non-Cargo fixtures."""
    repo = repo.resolve()
    raw = subprocess.run(
        ['git', '-C', str(repo), 'ls-files', '--cached', '--others', '--exclude-standard', '-z'],
        check=True, capture_output=True).stdout
    excluded = {'generated', 'vendor', 'vendored', '.git', '.codex', '.worktree', 'target'}
    selected = scope.resolve() if scope is not None else repo
    found = []
    for record in raw.split(b'\0'):
        if not record:
            continue
        name = os.fsdecode(record)
        relative = PurePosixPath(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError(f'Invalid project source path: {name}')
        path = repo / name
        if not name.endswith('.rs') or excluded.intersection(relative.parts):
            continue
        if path != selected and selected not in path.parents:
            continue
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents
                                    if parent != repo and repo in parent.parents):
            raise ValueError(f'Rust source cannot be a symbolic link: {name}')
        if path.is_file():
            found.append(name)
    return sorted(set(found))
