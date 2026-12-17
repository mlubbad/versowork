# backend/ocd_core/harness/checkpoints.py
"""Per-workspace file checkpoints for non-destructive rewind.

Snapshots pre-edit bytes (or a tombstone for newly created files) BEFORE a mutation,
and optionally records ``after_sha256``, file operation (``modify``, ``create``,
``delete``, ``rename``), and ``applied_hunks`` AFTER the mutation.

On restore:
- If the file on disk still matches ``after_sha256`` (or no post-edit metadata exists),
  restores ``before_blob`` directly (or unlinks newly created files / reverses renames).
- If the user edited the file manually AFTER the agent's change (``current_sha256 != after_sha256``),
  applies a reverse hunk patch so the agent's changes are undone WITHOUT destroying the
  user's unrelated manual edits in the same file. Overlapping edits report a conflict
  rather than silently overwriting manual work (unless ``force=True``).
"""
from __future__ import annotations

import difflib
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from .. import jsonstore
from .workspace_fs import JailError, resolve_in_workspace

MAX_CHECKPOINTS = 100


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_seg(name: str) -> str:
    seg = Path(str(name)).name
    return seg if seg and seg not in (".", "..") else "adhoc"


def _split_keepends(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def compute_applied_hunks(before_text: str, after_text: str, context: int = 2) -> list[dict]:
    """Compute structured hunks mapping ``before_text`` -> ``after_text`` with surrounding
    anchor lines so they can be reversed later even if unrelated lines shifted."""
    a = _split_keepends(before_text)
    b = _split_keepends(after_text)
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    hunks: list[dict] = []
    for group in matcher.get_grouped_opcodes(n=context):
        old_lines: list[str] = []
        new_lines: list[str] = []
        ctx_before: list[str] = []
        ctx_after: list[str] = []
        first_change = None
        last_change = None
        for idx, (tag, _i1, _i2, _j1, _j2) in enumerate(group):
            if tag != "equal":
                if first_change is None:
                    first_change = idx
                last_change = idx
        if first_change is None or last_change is None:
            continue
        for idx, (_tag, i1, i2, j1, j2) in enumerate(group):
            if idx < first_change:
                ctx_before.extend(b[j1:j2])
            elif idx > last_change:
                ctx_after.extend(b[j1:j2])
            else:
                old_lines.extend(a[i1:i2])
                new_lines.extend(b[j1:j2])
        _, i1_0, _, j1_0, _ = group[first_change]
        hunks.append({
            "old_start": i1_0,
            "new_start": j1_0,
            "ctx_before": ctx_before,
            "ctx_after": ctx_after,
            "old_lines": old_lines,
            "new_lines": new_lines,
        })
    return hunks


def _reverse_hunks_on_text(current_text: str, applied_hunks: list[dict]) -> tuple[bool, str]:
    """Attempt to reverse ``applied_hunks`` (replacing ``new_lines`` back with ``old_lines``)
    inside ``current_text`` while preserving manual edits on non-overlapping lines.
    Returns ``(ok, merged_text)``."""
    lines = _split_keepends(current_text)
    # Apply from bottom to top so earlier line indices don't shift prematurely
    ordered = sorted(applied_hunks, key=lambda h: int(h.get("new_start", 0)), reverse=True)

    for hunk in ordered:
        new_seq: list[str] = list(hunk.get("new_lines") or [])
        old_seq: list[str] = list(hunk.get("old_lines") or [])
        ctx_before: list[str] = list(hunk.get("ctx_before") or [])
        ctx_after: list[str] = list(hunk.get("ctx_after") or [])

        full_needle = ctx_before + new_seq + ctx_after
        matches: list[int] = []
        n_len = len(full_needle)
        if n_len == 0:
            continue
        for pos in range(0, len(lines) - n_len + 1):
            if lines[pos : pos + n_len] == full_needle:
                matches.append(pos)

        if len(matches) == 1:
            start = matches[0] + len(ctx_before)
            lines[start : start + len(new_seq)] = old_seq
            continue

        # Fallback: try matching bare new_seq if non-empty and unique across the file
        if new_seq:
            bare_matches = [
                pos
                for pos in range(0, len(lines) - len(new_seq) + 1)
                if lines[pos : pos + len(new_seq)] == new_seq
            ]
            if len(bare_matches) == 1:
                bstart = bare_matches[0]
                lines[bstart : bstart + len(new_seq)] = old_seq
                continue

        return False, current_text

    return True, "".join(lines)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".vw_ckpt_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


class CheckpointStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _ckpt_dir(self, checkpoint_id: str) -> Path:
        return self.root / _safe_seg(checkpoint_id)

    def _manifest_path(self, checkpoint_id: str) -> Path:
        return self._ckpt_dir(checkpoint_id) / "manifest.json"

    def _manifest(self, checkpoint_id: str) -> dict:
        man = jsonstore.load_json(self._manifest_path(checkpoint_id), {"files": {}})
        if not isinstance(man.get("files"), dict):
            return {"files": {}}
        return man

    def _prune_old_checkpoints(self) -> None:
        try:
            dirs = [p for p in self.root.iterdir() if p.is_dir()]
            if len(dirs) <= MAX_CHECKPOINTS:
                return
            dirs.sort(key=lambda p: p.stat().st_mtime)
            for stale in dirs[: len(dirs) - MAX_CHECKPOINTS]:
                shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass

    def snapshot_before_edit(self, checkpoint_id: str, workspace_root, rel_path: str) -> None:
        try:
            target = resolve_in_workspace(workspace_root, rel_path)
        except JailError:
            return
        rel = target.relative_to(Path(workspace_root).resolve()).as_posix()
        man = self._manifest(checkpoint_id)
        if "workspace" not in man:
            man["workspace"] = str(Path(workspace_root).resolve())
        if rel in man["files"]:
            return  # already snapshotted this turn — keep earliest state
        d = self._ckpt_dir(checkpoint_id)
        d.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            raw = target.read_bytes()
            blob = f"{len(man['files'])}.blob"
            (d / blob).write_bytes(raw)
            man["files"][rel] = {
                "blob": blob,
                "existed": True,
                "op": "modify",
                "before_sha256": _sha256_bytes(raw),
            }
        else:
            man["files"][rel] = {
                "blob": None,
                "existed": False,
                "op": "create",
                "before_sha256": None,
            }
        jsonstore.save_json(self._manifest_path(checkpoint_id), man)
        self._prune_old_checkpoints()

    def snapshot_after_edit(
        self,
        checkpoint_id: str,
        workspace_root,
        rel_path: str,
        *,
        op: str | None = None,
        new_rel_path: str | None = None,
    ) -> None:
        """Record the post-edit digest and applied hunks so ``restore`` can cleanly
        reverse agent edits without erasing subsequent manual user edits."""
        try:
            target = resolve_in_workspace(workspace_root, rel_path)
        except JailError:
            return
        root = Path(workspace_root).resolve()
        rel = target.relative_to(root).as_posix()
        man = self._manifest(checkpoint_id)
        meta = (man.get("files") or {}).get(rel)
        if not meta:
            return
        d = self._ckpt_dir(checkpoint_id)

        if op:
            meta["op"] = op
        if new_rel_path:
            dest_target = resolve_in_workspace(workspace_root, new_rel_path)
            meta["new_path"] = dest_target.relative_to(root).as_posix()
            actual_file = dest_target
        else:
            actual_file = target

        if actual_file.is_file():
            after_raw = actual_file.read_bytes()
            meta["after_sha256"] = _sha256_bytes(after_raw)
            if meta.get("existed") and meta.get("blob") and (d / meta["blob"]).is_file():
                try:
                    before_text = (d / meta["blob"]).read_bytes().decode("utf-8")
                    after_text = after_raw.decode("utf-8")
                    meta["applied_hunks"] = compute_applied_hunks(before_text, after_text)
                except UnicodeDecodeError:
                    meta["applied_hunks"] = None
        else:
            meta["after_sha256"] = None
            if meta.get("existed") and not op:
                meta["op"] = "delete"

        jsonstore.save_json(self._manifest_path(checkpoint_id), man)

    def list(self, checkpoint_id: str) -> list[dict]:
        man = self._manifest(checkpoint_id)
        if not man.get("files"):
            return []
        return [{"checkpoint_id": checkpoint_id, "files": sorted(man["files"].keys())}]

    def owned_by(self, checkpoint_id: str, workspace_root) -> bool:
        man = self._manifest(checkpoint_id)
        stamp = man.get("workspace")
        if not stamp or not man.get("files"):
            return False
        return os.path.normcase(stamp) == os.path.normcase(str(Path(workspace_root).resolve()))

    def restore_detailed(
        self,
        checkpoint_id: str,
        workspace_root,
        what: str = "files",
        *,
        force: bool = False,
    ) -> dict:
        if what not in ("files", "both"):
            return {"restored": 0, "restored_files": [], "preserved_manual_edits": [], "conflicts": []}
        if not self.owned_by(checkpoint_id, workspace_root):
            return {"restored": 0, "restored_files": [], "preserved_manual_edits": [], "conflicts": []}

        man = self._manifest(checkpoint_id)
        d = self._ckpt_dir(checkpoint_id)
        restored_files: list[str] = []
        preserved_manual: list[str] = []
        conflicts: list[str] = []

        for rel, meta in (man.get("files") or {}).items():
            try:
                target = resolve_in_workspace(workspace_root, rel)
            except JailError:
                continue

            op = meta.get("op") or ("modify" if meta.get("existed") else "create")
            after_sha = meta.get("after_sha256")
            blob_name = meta.get("blob")
            blob_path = (d / blob_name) if blob_name else None

            try:
                if op == "rename" and meta.get("new_path"):
                    dest = resolve_in_workspace(workspace_root, meta["new_path"])
                    if target.exists() and not force:
                        conflicts.append(rel)
                        continue
                    if dest.is_file():
                        cur_raw = dest.read_bytes()
                        cur_sha = _sha256_bytes(cur_raw)
                        if after_sha and cur_sha != after_sha and meta.get("applied_hunks") is not None:
                            try:
                                ok_rev, merged = _reverse_hunks_on_text(
                                    cur_raw.decode("utf-8"), meta["applied_hunks"]
                                )
                            except UnicodeDecodeError:
                                ok_rev, merged = False, ""
                            if not ok_rev and not force:
                                conflicts.append(rel)
                                continue
                            if ok_rev:
                                _atomic_write_bytes(target, merged.encode("utf-8"))
                                dest.unlink()
                                restored_files.append(rel)
                                preserved_manual.append(rel)
                                continue
                        if blob_path and blob_path.is_file() and (force or not after_sha or cur_sha == after_sha):
                            _atomic_write_bytes(target, blob_path.read_bytes())
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            os.replace(dest, target)
                            if after_sha and cur_sha != after_sha:
                                preserved_manual.append(rel)
                        if dest.exists():
                            dest.unlink()
                        restored_files.append(rel)
                    continue

                if not meta.get("existed"):
                    # File was newly created by the agent/patch
                    if target.is_file():
                        cur_sha = _sha256_bytes(target.read_bytes())
                        if after_sha and cur_sha != after_sha and not force:
                            conflicts.append(rel)
                            continue
                        target.unlink()
                        restored_files.append(rel)
                    continue

                if op == "delete":
                    if target.exists() and not force:
                        conflicts.append(rel)
                        continue
                    if blob_path and blob_path.is_file():
                        _atomic_write_bytes(target, blob_path.read_bytes())
                        restored_files.append(rel)
                    continue

                # Modify of an existing file
                if not blob_path or not blob_path.is_file():
                    continue
                if not target.is_file():
                    if not force and after_sha:
                        conflicts.append(rel)
                        continue
                    _atomic_write_bytes(target, blob_path.read_bytes())
                    restored_files.append(rel)
                    continue

                cur_raw = target.read_bytes()
                cur_sha = _sha256_bytes(cur_raw)
                if not after_sha or cur_sha == after_sha or force:
                    _atomic_write_bytes(target, blob_path.read_bytes())
                    restored_files.append(rel)
                    continue

                # User edited this file after the agent's patch! Attempt non-destructive reverse hunk patch.
                applied_hunks = meta.get("applied_hunks")
                if applied_hunks is not None:
                    try:
                        cur_text = cur_raw.decode("utf-8")
                        ok_rev, merged = _reverse_hunks_on_text(cur_text, applied_hunks)
                    except UnicodeDecodeError:
                        ok_rev, merged = False, ""
                    if ok_rev:
                        _atomic_write_bytes(target, merged.encode("utf-8"))
                        restored_files.append(rel)
                        preserved_manual.append(rel)
                        continue

                # Direct overlap on the exact lines modified by the user — protect manual work!
                conflicts.append(rel)
            except OSError:
                continue

        return {
            "restored": len(restored_files),
            "restored_files": restored_files,
            "preserved_manual_edits": preserved_manual,
            "conflicts": conflicts,
        }

    def restore(self, checkpoint_id: str, workspace_root, what: str = "files") -> int:
        return self.restore_detailed(checkpoint_id, workspace_root, what=what, force=False)["restored"]
