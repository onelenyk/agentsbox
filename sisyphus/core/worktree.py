"""Git worktree manager for parallel agent isolation."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

WORKSPACE_ROOT = os.environ.get("WORKSPACE_ROOT", "/workspace")
REPOS_DIR = Path(WORKSPACE_ROOT) / "repos"


def init_bare_clone(repo_url: str, bare_path: str) -> str:
    """Create a bare git clone. Returns the bare repo path."""
    bare = Path(bare_path)
    if not bare.exists():
        result = subprocess.run(
            ["git", "clone", "--bare", repo_url, str(bare)],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"Failed to clone {repo_url}: {result.stderr}")
    return str(bare)


def create_worktree(bare_path: str, run_id: str, step_id: str,
                    branch: str = "main", detach: bool = False) -> str:
    """Create or refresh a worker worktree for *branch*.

    Engineers get it attached so commits advance the branch; read-only roles
    get it detached because only one worktree may hold a branch attached."""
    worktree_dir = (REPOS_DIR / "worktrees").resolve()
    worktree_path = worktree_dir / f"{run_id}_{step_id}"

    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True)

    if worktree_path.exists():
        res = None
        if detach:
            res = git(worktree_path, "checkout", "--detach", branch)
        elif git(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip() != branch:
            # An agent moved the checkout to another branch; never let a
            # re-spawn inherit it — its commits would miss the MR.
            res = git(worktree_path, "checkout", branch)
        if res is not None and res.returncode != 0:
            raise RuntimeError(f"Failed to refresh worktree to {branch}: {res.stderr.strip()}")
        return str(worktree_path)

    worktree_dir.mkdir(parents=True, exist_ok=True)

    def add(extra=()):
        return git(bare_path, "worktree", "add", *extra, str(worktree_path), branch)

    result = add(("--detach",) if detach else ())
    if result.returncode and "already registered worktree" in result.stderr:
        git(bare_path, "worktree", "prune")
        result = add(("--detach",) if detach else ())
    if result.returncode and "already used by worktree" in result.stderr and not detach:
        result = add(("--detach",))
    if result.returncode:
        raise RuntimeError(f"Failed to create worktree: {result.stderr}")
    return str(worktree_path)


def remove_worktree(bare_path: str, run_id: str, step_id: str,
                    force: bool = True) -> bool:
    """Remove a git worktree. Returns True if successful."""
    worktree_path = (REPOS_DIR / "worktrees" / f"{run_id}_{step_id}").resolve()

    if not worktree_path.exists():
        return True

    cmd = ["git", "-C", bare_path, "worktree", "remove",
           str(worktree_path)]
    if force:
        cmd.append("--force")

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0 and worktree_path.exists():
        shutil.rmtree(str(worktree_path), ignore_errors=True)

    return True


def set_access(worktree_path: str, level: str):
    """Set file access permissions on a worktree recursively.

    Modes for directories:
      read    → 555 (r-xr-xr-x)
      analyze → 755 (rwxr-xr-x)
      edit    → 755 (rwxr-xr-x)

    Files under a read-only directory get 444 (r--r--r--).
    Files under a writable directory get 644 (rw-r--r--).
    """
    mode_map = {
        "read": (stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP
                 | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH),
        "analyze": (stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP
                    | stat.S_IROTH | stat.S_IXOTH),
        "edit": (stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP
                 | stat.S_IROTH | stat.S_IXOTH),
    }
    # core.worker calls set_access(path, "write") — alias it to "edit" so the
    # call actually chmods instead of silently no-opping on an unknown level.
    mode_map["write"] = mode_map["edit"]
    mode = mode_map.get(level)
    if mode is None:
        return

    path = Path(worktree_path)
    if not path.exists():
        return

    # Apply recursively to all files and directories
    for entry in path.rglob("*"):
        try:
            if entry.is_dir():
                entry.chmod(mode)
            elif entry.is_file():
                file_mode = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
                if mode & stat.S_IWUSR:
                    file_mode |= stat.S_IWUSR
                # set_access governs read/write access, not executability. Keep
                # whatever exec bits the file already carries: flattening every
                # file to 0644/0444 is what silently dropped the executable bit
                # on tracked scripts (tools/goal_report.py, desktop/build.sh —
                # 100755 in main, restored by hand four times) into agent
                # commits via `git add -A`.
                file_mode |= entry.stat().st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                entry.chmod(file_mode)
        except OSError:
            pass
    # Root directory
    path.chmod(mode)


def get_repo_name_from_url(repo_url: str) -> str:
    """Extract repo name from Git URL."""
    name = repo_url.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name
