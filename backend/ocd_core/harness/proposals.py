"""Staged multi-file and per-hunk patch proposals (VersoWork Code Phase 1).

Proposals stage file edits (``modify``, ``create``, ``delete``, ``rename``) WITHOUT
mutating the repository until the user reviews and approves individual files/hunks.
Every proposal captures ``base_sha256`` and surrounding context lines per hunk:
- If the user subsequently edits the same target lines manually, the affected hunk is
  marked ``stale`` and ``apply`` refuses to clobber manual work (offering refresh).
- If the user edits unrelated lines in the same file, clean hunks relocate safely via
  unique context matching without disturbing the user's manual edits.
- Applying is atomic across files and records a ``CheckpointStore`` entry so rewind
  reverses only the approved changes.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .. import jsonstore
from .checkpoints import CheckpointStore
from .workspace_fs import JailError, resolve_in_workspace
from .workspace_ops import ProtectedPathError, is_protected_path

MAX_PROPOSALS = 80


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _split_keepends(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _compute_hunks(file_idx: int, before_text: str, after_text: str, context: int = 3) -> list[dict]:
    a = _split_keepends(before_text)
    b = _split_keepends(after_text)
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    hunks: list[dict] = []
    h_num = 0
    for group in matcher.get_grouped_opcodes(n=context):
        first_change = None
        last_change = None
        for idx, (tag, *_rest) in enumerate(group):
            if tag != "equal":
                if first_change is None:
                    first_change = idx
                last_change = idx
        if first_change is None or last_change is None:
            continue
        h_num += 1
        i1_all = group[0][1]
        i2_all = group[-1][2]
        j1_all = group[0][3]
        j2_all = group[-1][4]
        header = f"@@ -{i1_all + 1},{i2_all - i1_all} +{j1_all + 1},{j2_all - j1_all} @@"

        ctx_before: list[str] = []
        ctx_after: list[str] = []
        old_lines: list[str] = []
        new_lines: list[str] = []
        diff_lines: list[str] = [header]

        for idx, (tag, i1, i2, j1, j2) in enumerate(group):
            if idx < first_change:
                ctx_before.extend(a[i1:i2])
                for ln in a[i1:i2]:
                    diff_lines.append(" " + ln.rstrip("\r\n"))
            elif idx > last_change:
                ctx_after.extend(a[i1:i2])
                for ln in a[i1:i2]:
                    diff_lines.append(" " + ln.rstrip("\r\n"))
            else:
                if tag == "equal":
                    old_lines.extend(a[i1:i2])
                    new_lines.extend(b[j1:j2])
                    for ln in a[i1:i2]:
                        diff_lines.append(" " + ln.rstrip("\r\n"))
                else:
                    if tag in ("replace", "delete"):
                        old_lines.extend(a[i1:i2])
                        for ln in a[i1:i2]:
                            diff_lines.append("-" + ln.rstrip("\r\n"))
                    if tag in ("replace", "insert"):
                        new_lines.extend(b[j1:j2])
                        for ln in b[j1:j2]:
                            diff_lines.append("+" + ln.rstrip("\r\n"))

        _, c_i1, c_i2, c_j1, c_j2 = group[first_change]
        _, l_i1, l_i2, l_j1, l_j2 = group[last_change]
        hunks.append({
            "id": f"f{file_idx}_h{h_num}",
            "header": header,
            "old_start": c_i1 + 1,
            "old_count": l_i2 - c_i1,
            "new_start": c_j1 + 1,
            "new_count": l_j2 - c_j1,
            "ctx_before": ctx_before,
            "ctx_after": ctx_after,
            "old_lines": old_lines,
            "new_lines": new_lines,
            "diff_text": "\n".join(diff_lines),
        })
    return hunks


def _locate_hunk_in_lines(current_lines: list[str], hunk: dict) -> int | None:
    """Return the exact start index of ``hunk['old_lines']`` inside ``current_lines``
    if and only if ``ctx_before + old_lines + ctx_after`` (or unique non-empty ``old_lines``)
    matches unambiguously. Returns ``None`` if stale/conflicting."""
    ctx_before: list[str] = list(hunk.get("ctx_before") or [])
    old_seq: list[str] = list(hunk.get("old_lines") or [])
    ctx_after: list[str] = list(hunk.get("ctx_after") or [])
    needle = ctx_before + old_seq + ctx_after
    n_len = len(needle)

    if n_len == 0:
        return 0 if len(current_lines) == 0 else None

    matches = [
        pos
        for pos in range(0, len(current_lines) - n_len + 1)
        if current_lines[pos : pos + n_len] == needle
    ]
    if len(matches) == 1:
        return matches[0] + len(ctx_before)

    # Disambiguate multiple identical context matches ONLY if exact original line position still matches
    expected_pos = max(0, int(hunk.get("old_start", 1)) - 1 - len(ctx_before))
    if expected_pos in matches:
        return expected_pos + len(ctx_before)

    return None


def _apply_selected_hunks_to_text(current_text: str, selected_hunks: list[dict]) -> tuple[bool, str, list[str]]:
    """Apply ``selected_hunks`` to ``current_text`` in reverse line order.
    Returns ``(all_ok, new_text, stale_hunk_ids)``."""
    lines = _split_keepends(current_text)
    ordered = sorted(selected_hunks, key=lambda h: int(h.get("old_start", 1)), reverse=True)
    placements: list[tuple[int, int, list[str], str]] = []
    stale_ids: list[str] = []

    for h in ordered:
        pos = _locate_hunk_in_lines(lines, h)
        if pos is None:
            stale_ids.append(h["id"])
        else:
            old_len = len(h.get("old_lines") or [])
            placements.append((pos, old_len, list(h.get("new_lines") or []), h["id"]))

    if stale_ids:
        return False, current_text, stale_ids

    # Ensure no two selected placements overlap after relocation
    placements.sort(key=lambda item: item[0], reverse=True)
    prev_start: int | None = None
    for pos, old_len, _new_seq, hid in placements:
        if prev_start is not None and pos + old_len > prev_start:
            stale_ids.append(hid)
        prev_start = pos
    if stale_ids:
        return False, current_text, stale_ids

    for pos, old_len, new_seq, _hid in placements:
        lines[pos : pos + old_len] = new_seq

    return True, "".join(lines), []


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".vw_prop_")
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


PROPOSE_PATCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "propose_patch",
        "description": (
            "Stage a multi-file code patch for developer review and per-hunk approval in "
            "the Code workspace WITHOUT immediately overwriting repository files on disk. "
            "Supports 'modify', 'create', 'delete', and 'rename' operations."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Concise summary of why these changes are proposed.",
                },
                "edits": {
                    "type": "array",
                    "description": "Ordered file changes in this patch proposal.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "op": {
                                "type": "string",
                                "enum": ["modify", "create", "delete", "rename"],
                                "description": "File operation type (default: modify).",
                            },
                            "path": {
                                "type": "string",
                                "description": "Workspace-relative file path.",
                            },
                            "new_path": {
                                "type": "string",
                                "description": "Destination workspace-relative path when op='rename'.",
                            },
                            "old_text": {
                                "type": "string",
                                "description": "For op='modify': exact existing span to replace (optional if full content provided).",
                            },
                            "new_text": {
                                "type": "string",
                                "description": "For op='modify': replacement span corresponding to old_text.",
                            },
                            "content": {
                                "type": "string",
                                "description": "Full proposed file content for 'create', 'modify', or 'rename' with edits.",
                            },
                        },
                        "required": ["path"],
                    },
                },
            },
            "required": ["summary", "edits"],
        },
    },
}


class StaleProposalError(RuntimeError):
    def __init__(self, message: str, stale_files: list[str], stale_hunks: list[str]):
        super().__init__(message)
        self.stale_files = stale_files
        self.stale_hunks = stale_hunks


class ProposalStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, proposal_id: str) -> Path:
        seg = Path(str(proposal_id)).name
        if not seg or seg in (".", ".."):
            raise ValueError("invalid proposal id")
        return self.root / f"{seg}.json"

    def _prune(self) -> None:
        try:
            files = sorted(self.root.glob("*.json"), key=lambda p: p.stat().st_mtime)
            if len(files) > MAX_PROPOSALS:
                for old in files[: len(files) - MAX_PROPOSALS]:
                    old.unlink(missing_ok=True)
        except OSError:
            pass

    def create_proposal(
        self,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        edits: list[dict[str, Any]],
        summary: str = "",
        turn_id: str | None = None,
        session_id: str | None = None,
        protected_globs: list[str] | None = None,
    ) -> dict[str, Any]:
        if not edits:
            raise ValueError("proposal requires at least one file edit")

        root = Path(workspace_root).resolve()
        pid = f"prop_{uuid.uuid4().hex[:12]}"
        file_entries: list[dict[str, Any]] = []

        for f_idx, raw_edit in enumerate(edits, start=1):
            op = str(raw_edit.get("op") or "modify").strip().lower()
            if op not in ("modify", "create", "delete", "rename"):
                raise ValueError(f"unsupported edit op: {op!r}")

            rel_in = str(raw_edit.get("path") or "").strip()
            if not rel_in:
                raise ValueError("edit path is required")
            target = resolve_in_workspace(root, rel_in)
            canon_path = target.relative_to(root).as_posix()
            protected = is_protected_path(canon_path, protected_globs)

            new_canon_path: str | None = None
            if op == "rename":
                new_in = str(raw_edit.get("new_path") or "").strip()
                if not new_in:
                    raise ValueError(f"rename requires new_path for {canon_path}")
                dest = resolve_in_workspace(root, new_in)
                new_canon_path = dest.relative_to(root).as_posix()
                if dest.exists() and dest != target:
                    raise ValueError(f"rename destination already exists: {new_canon_path}")
                protected = protected or is_protected_path(new_canon_path, protected_globs)

            if op == "create":
                if target.exists():
                    raise ValueError(f"cannot create existing file (use modify): {canon_path}")
                base_text = ""
                base_sha = ""
                proposed_text = str(raw_edit.get("content") if raw_edit.get("content") is not None else raw_edit.get("new_text") or "")
                hunks = _compute_hunks(f_idx, "", proposed_text)
                if not hunks:
                    hunks = [{
                        "id": f"f{f_idx}_h1",
                        "header": "@@ -0,0 +1,0 @@",
                        "old_start": 1,
                        "old_count": 0,
                        "new_start": 1,
                        "new_count": 0,
                        "ctx_before": [],
                        "ctx_after": [],
                        "old_lines": [],
                        "new_lines": [],
                        "diff_text": "@@ -0,0 +1,0 @@",
                    }]
            elif op == "delete":
                if not target.is_file():
                    raise ValueError(f"cannot delete non-existent file: {canon_path}")
                raw_bytes = target.read_bytes()
                base_sha = _sha256_bytes(raw_bytes)
                base_text = raw_bytes.decode("utf-8")
                proposed_text = ""
                hunks = _compute_hunks(f_idx, base_text, "")
            else:
                # modify or rename
                if not target.is_file():
                    raise ValueError(f"file does not exist: {canon_path}")
                raw_bytes = target.read_bytes()
                base_sha = _sha256_bytes(raw_bytes)
                base_text = raw_bytes.decode("utf-8")
                if raw_edit.get("content") is not None:
                    proposed_text = str(raw_edit["content"])
                elif raw_edit.get("old_text") is not None:
                    old_t = str(raw_edit["old_text"])
                    new_t = str(raw_edit.get("new_text") or "")
                    count = base_text.count(old_t)
                    if count == 0:
                        raise ValueError(f"old_text not found in {canon_path}")
                    if count > 1:
                        raise ValueError(f"old_text matches {count} locations in {canon_path}; include more context")
                    proposed_text = base_text.replace(old_t, new_t, 1)
                elif op == "rename":
                    proposed_text = base_text
                else:
                    raise ValueError(f"modify requires either 'content' or 'old_text'/'new_text' for {canon_path}")
                hunks = _compute_hunks(f_idx, base_text, proposed_text)
                if op == "modify" and not hunks:
                    raise ValueError(f"proposed edit produces no changes in {canon_path}")

            file_entries.append({
                "file_id": f"f{f_idx}",
                "op": op,
                "path": canon_path,
                "new_path": new_canon_path,
                "protected": protected,
                "base_sha256": base_sha,
                "base_content": base_text,
                "proposed_content": proposed_text,
                "hunks": hunks,
            })

        proposal = {
            "id": pid,
            "workspace_id": workspace_id,
            "workspace_root": str(root),
            "turn_id": turn_id or f"turn_{pid}",
            "session_id": session_id,
            "summary": summary.strip(),
            "status": "pending",
            "created_at": time.time(),
            "checkpoint_id": None,
            "files": file_entries,
        }
        jsonstore.save_json(self._path(pid), proposal)
        self._prune()
        return self.inspect_proposal(pid, workspace_id=workspace_id, workspace_root=root)

    def _load_owned(self, proposal_id: str, *, workspace_id: str, workspace_root: str | Path) -> dict[str, Any]:
        p = self._path(proposal_id)
        if not p.is_file():
            raise FileNotFoundError(f"unknown proposal: {proposal_id}")
        data = jsonstore.load_json(p, {})
        root_str = str(Path(workspace_root).resolve())
        if data.get("workspace_id") != workspace_id or os.path.normcase(data.get("workspace_root", "")) != os.path.normcase(root_str):
            raise FileNotFoundError(f"proposal {proposal_id} does not belong to workspace {workspace_id}")
        return data

    def list_proposals(self, *, workspace_id: str, workspace_root: str | Path) -> list[dict[str, Any]]:
        root_norm = os.path.normcase(str(Path(workspace_root).resolve()))
        items: list[dict[str, Any]] = []
        for p in sorted(self.root.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True):
            data = jsonstore.load_json(p, {})
            if data.get("workspace_id") == workspace_id and os.path.normcase(data.get("workspace_root", "")) == root_norm:
                items.append(self.inspect_proposal(data["id"], workspace_id=workspace_id, workspace_root=workspace_root))
        return items

    def inspect_proposal(
        self,
        proposal_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
    ) -> dict[str, Any]:
        """Return proposal enriched with live on-disk staleness per file and per hunk."""
        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        root = Path(workspace_root).resolve()
        is_pending = data.get("status") == "pending"

        any_stale = False
        enriched_files: list[dict[str, Any]] = []
        for f_entry in data.get("files") or []:
            f_copy = dict(f_entry)
            hunks_copy = [dict(h) for h in (f_entry.get("hunks") or [])]
            file_stale = False
            stale_reason = ""

            if is_pending:
                try:
                    target = resolve_in_workspace(root, f_entry["path"])
                except JailError:
                    target = None
                    file_stale = True
                    stale_reason = "Target path escaped workspace jail"

                op = f_entry["op"]
                if target is not None:
                    if op == "create":
                        if target.exists():
                            file_stale = True
                            stale_reason = "File was created manually after proposal was staged"
                    elif op in ("delete", "rename"):
                        if not target.is_file():
                            file_stale = True
                            stale_reason = "Source file no longer exists on disk"
                        else:
                            cur_raw = target.read_bytes()
                            cur_sha = _sha256_bytes(cur_raw)
                            if op == "delete" and cur_sha != f_entry["base_sha256"]:
                                file_stale = True
                                stale_reason = "File was modified manually after delete was proposed"
                            elif op == "rename":
                                dest = resolve_in_workspace(root, f_entry["new_path"])
                                if dest.exists() and dest != target:
                                    file_stale = True
                                    stale_reason = "Rename destination now exists on disk"
                                elif cur_sha != f_entry["base_sha256"]:
                                    cur_lines = _split_keepends(cur_raw.decode("utf-8", errors="replace"))
                                    for h in hunks_copy:
                                        if _locate_hunk_in_lines(cur_lines, h) is None:
                                            h["stale"] = True
                                            file_stale = True
                                            stale_reason = "Manual edits overlap proposed changes"
                                        else:
                                            h["stale"] = False
                    elif op == "modify":
                        if not target.is_file():
                            file_stale = True
                            stale_reason = "Target file was removed from disk"
                            for h in hunks_copy:
                                h["stale"] = True
                        else:
                            cur_raw = target.read_bytes()
                            cur_sha = _sha256_bytes(cur_raw)
                            f_copy["current_sha256"] = cur_sha
                            if cur_sha == f_entry["base_sha256"]:
                                for h in hunks_copy:
                                    h["stale"] = False
                            else:
                                cur_lines = _split_keepends(cur_raw.decode("utf-8", errors="replace"))
                                for h in hunks_copy:
                                    if _locate_hunk_in_lines(cur_lines, h) is None:
                                        h["stale"] = True
                                        file_stale = True
                                        stale_reason = "Manual edit overlaps proposed lines — refresh instead of overwriting"
                                    else:
                                        h["stale"] = False

                if file_stale:
                    for h in hunks_copy:
                        if "stale" not in h:
                            h["stale"] = True
                else:
                    for h in hunks_copy:
                        h.setdefault("stale", False)

            f_copy["stale"] = file_stale
            f_copy["stale_reason"] = stale_reason
            f_copy["hunks"] = hunks_copy
            if file_stale:
                any_stale = True
            enriched_files.append(f_copy)

        out = dict(data)
        out["files"] = enriched_files
        out["has_stale"] = any_stale
        return out

    def decline_proposal(
        self,
        proposal_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
    ) -> dict[str, Any]:
        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        data["status"] = "declined"
        jsonstore.save_json(self._path(proposal_id), data)
        return self.inspect_proposal(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)

    def apply_proposal(
        self,
        proposal_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        checkpoint_store: CheckpointStore,
        accepted_hunk_ids: list[str] | None = None,
        declined_file_paths: list[str] | None = None,
        allow_protected: bool = False,
        target_root_override: Path | None = None,
        persist_status: bool = True,
    ) -> dict[str, Any]:
        """Validate all selected files/hunks in memory FIRST, then commit atomically.
        ``target_root_override`` lets ``test_runner`` apply a proposal inside a disposable
        git worktree without touching the user's main checkout or marking the proposal applied."""
        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        if persist_status and data.get("status") == "applied":
            raise ValueError(f"proposal {proposal_id} has already been applied")

        exec_root = Path(target_root_override or workspace_root).resolve()
        declined_files = set(declined_file_paths or [])
        hunk_filter = set(accepted_hunk_ids) if accepted_hunk_ids is not None else None

        # Pass 1: In-memory validation & computation (zero disk writes!)
        plan_ops: list[dict[str, Any]] = []
        stale_files: list[str] = []
        stale_hunks: list[str] = []

        for f_entry in data.get("files") or []:
            path = f_entry["path"]
            if path in declined_files:
                continue
            op = f_entry["op"]
            all_hunks = f_entry.get("hunks") or []
            chosen_hunks = (
                [h for h in all_hunks if h["id"] in hunk_filter]
                if hunk_filter is not None
                else list(all_hunks)
            )
            # For a pure rename with 0 content hunks, include unless explicitly declined or empty hunk_filter excluded all
            if op == "rename" and not all_hunks and (hunk_filter is None or f_entry["file_id"] in hunk_filter):
                chosen_hunks = []
            elif not chosen_hunks:
                continue

            if f_entry.get("protected") and not allow_protected:
                raise ProtectedPathError(f"protected file requires explicit approval: {path}")

            target = resolve_in_workspace(exec_root, path)
            dest = resolve_in_workspace(exec_root, f_entry["new_path"]) if op == "rename" else None

            if op == "create":
                if target.exists():
                    stale_files.append(path)
                    stale_hunks.extend(h["id"] for h in chosen_hunks)
                    continue
                ok_apply, final_text, bad = _apply_selected_hunks_to_text("", chosen_hunks)
                if not ok_apply:
                    stale_files.append(path)
                    stale_hunks.extend(bad)
                    continue
                plan_ops.append({"op": "create", "path": path, "target": target, "bytes": final_text.encode("utf-8")})

            elif op == "delete":
                if len(chosen_hunks) < len(all_hunks):
                    # Partial hunk rejection on a delete turns into a modify retaining un-deleted lines
                    if not target.is_file():
                        stale_files.append(path)
                        continue
                    cur_text = target.read_bytes().decode("utf-8")
                    ok_apply, final_text, bad = _apply_selected_hunks_to_text(cur_text, chosen_hunks)
                    if not ok_apply:
                        stale_files.append(path)
                        stale_hunks.extend(bad)
                        continue
                    plan_ops.append({"op": "modify", "path": path, "target": target, "bytes": final_text.encode("utf-8")})
                else:
                    if not target.is_file() or _sha256_bytes(target.read_bytes()) != f_entry["base_sha256"]:
                        stale_files.append(path)
                        stale_hunks.extend(h["id"] for h in chosen_hunks)
                        continue
                    plan_ops.append({"op": "delete", "path": path, "target": target})

            elif op == "rename":
                assert dest is not None
                if not target.is_file() or (dest.exists() and dest != target):
                    stale_files.append(path)
                    stale_hunks.extend(h["id"] for h in chosen_hunks)
                    continue
                cur_text = target.read_bytes().decode("utf-8")
                if chosen_hunks:
                    ok_apply, final_text, bad = _apply_selected_hunks_to_text(cur_text, chosen_hunks)
                    if not ok_apply:
                        stale_files.append(path)
                        stale_hunks.extend(bad)
                        continue
                else:
                    if _sha256_bytes(target.read_bytes()) != f_entry["base_sha256"]:
                        stale_files.append(path)
                        continue
                    final_text = cur_text
                plan_ops.append({
                    "op": "rename",
                    "path": path,
                    "new_path": f_entry["new_path"],
                    "target": target,
                    "dest": dest,
                    "bytes": final_text.encode("utf-8"),
                })

            elif op == "modify":
                if not target.is_file():
                    stale_files.append(path)
                    stale_hunks.extend(h["id"] for h in chosen_hunks)
                    continue
                cur_text = target.read_bytes().decode("utf-8")
                ok_apply, final_text, bad = _apply_selected_hunks_to_text(cur_text, chosen_hunks)
                if not ok_apply:
                    stale_files.append(path)
                    stale_hunks.extend(bad)
                    continue
                plan_ops.append({"op": "modify", "path": path, "target": target, "bytes": final_text.encode("utf-8")})

        if stale_files or stale_hunks:
            raise StaleProposalError(
                "One or more target files changed on disk and overlap proposed hunks; manual edits were kept untouched.",
                sorted(set(stale_files)),
                sorted(set(stale_hunks)),
            )

        if not plan_ops:
            raise ValueError("no hunks or files selected to apply")

        # Pass 2: Snapshot checkpoint BEFORE touching disk, then apply atomically
        ckpt_id = data.get("turn_id") or data["id"]
        if persist_status:
            for item in plan_ops:
                checkpoint_store.snapshot_before_edit(ckpt_id, exec_root, item["path"])

        applied_files: list[dict[str, Any]] = []
        try:
            for item in plan_ops:
                iop = item["op"]
                target: Path = item["target"]
                if iop in ("create", "modify"):
                    _atomic_write_bytes(target, item["bytes"])
                    if persist_status:
                        checkpoint_store.snapshot_after_edit(ckpt_id, exec_root, item["path"], op=iop)
                    applied_files.append({
                        "path": item["path"],
                        "op": iop,
                        "sha256": _sha256_bytes(item["bytes"]),
                    })
                elif iop == "delete":
                    target.unlink()
                    if persist_status:
                        checkpoint_store.snapshot_after_edit(ckpt_id, exec_root, item["path"], op="delete")
                    applied_files.append({"path": item["path"], "op": "delete", "sha256": None})
                elif iop == "rename":
                    dest_p: Path = item["dest"]
                    _atomic_write_bytes(dest_p, item["bytes"])
                    if dest_p != target and target.exists():
                        target.unlink()
                    if persist_status:
                        checkpoint_store.snapshot_after_edit(
                            ckpt_id, exec_root, item["path"], op="rename", new_rel_path=item["new_path"]
                        )
                    applied_files.append({
                        "path": item["path"],
                        "new_path": item["new_path"],
                        "op": "rename",
                        "sha256": _sha256_bytes(item["bytes"]),
                    })
        except Exception:
            if persist_status:
                checkpoint_store.restore_detailed(ckpt_id, exec_root, force=True)
            raise

        if persist_status:
            data["status"] = "applied"
            data["checkpoint_id"] = ckpt_id
            data["applied_files"] = applied_files
            jsonstore.save_json(self._path(proposal_id), data)

        return {
            "ok": True,
            "proposal_id": proposal_id,
            "checkpoint_id": ckpt_id if persist_status else None,
            "applied_files": applied_files,
        }

    # --- Anchored Per-Hunk Review Comments & Structured Revision Prompt (SKY-1181) ---

    def add_review_comment(
        self,
        proposal_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        file_path: str,
        hunk_id: str,
        body: str,
        line_hint: int | None = None,
    ) -> dict[str, Any]:
        """Attach an anchored reviewer comment to a specific file + hunk on a proposal."""
        text = (body or "").strip()
        if not text:
            raise ValueError("review comment must not be empty")
        if len(text) > 4000:
            raise ValueError("review comment exceeds 4000 characters")

        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        matched_file = None
        matched_hunk = None
        for f_entry in data.get("files") or []:
            if f_entry.get("path") == file_path:
                matched_file = f_entry
                for h in f_entry.get("hunks") or []:
                    if h.get("id") == hunk_id:
                        matched_hunk = h
                        break
                break
        if matched_file is None or matched_hunk is None:
            raise ValueError(f"Hunk '{hunk_id}' on file '{file_path}' not found in proposal '{proposal_id}'")

        comments: list[dict[str, Any]] = list(data.get("comments") or [])
        comment_rec = {
            "id": f"rc_{uuid.uuid4().hex[:10]}",
            "proposal_id": proposal_id,
            "file_path": file_path,
            "hunk_id": hunk_id,
            "hunk_header": matched_hunk.get("header", ""),
            "line_hint": line_hint if line_hint is not None else matched_hunk.get("new_start", 1),
            "body": text,
            "created_at": time.time(),
        }
        comments.append(comment_rec)
        data["comments"] = comments
        jsonstore.save_json(self._path(proposal_id), data)
        return self.inspect_proposal(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)

    def delete_review_comment(
        self,
        proposal_id: str,
        comment_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
    ) -> dict[str, Any]:
        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        before = list(data.get("comments") or [])
        after = [c for c in before if c.get("id") != comment_id]
        if len(after) == len(before):
            raise FileNotFoundError(f"comment not found: {comment_id}")
        data["comments"] = after
        jsonstore.save_json(self._path(proposal_id), data)
        return self.inspect_proposal(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)

    def format_revision_prompt(
        self,
        proposal_id: str,
        *,
        workspace_id: str,
        workspace_root: str | Path,
        extra_note: str = "",
    ) -> dict[str, Any]:
        """Compile anchored hunk review comments into a surgical revision prompt for the coding agent."""
        data = self._load_owned(proposal_id, workspace_id=workspace_id, workspace_root=workspace_root)
        comments: list[dict[str, Any]] = list(data.get("comments") or [])
        if not comments and not extra_note.strip():
            raise ValueError("Add at least one anchored hunk review comment before requesting a revision")

        hunk_lookup: dict[tuple[str, str], dict[str, Any]] = {}
        for f_entry in data.get("files") or []:
            for h in f_entry.get("hunks") or []:
                hunk_lookup[(f_entry["path"], h["id"])] = h

        blocks: list[str] = [
            f'<patch_review_feedback proposal_id="{proposal_id}" summary="{(data.get("summary") or "").replace(chr(34), "")}">'
        ]
        for c in comments:
            h_obj = hunk_lookup.get((c["file_path"], c["hunk_id"])) or {}
            diff_excerpt = (h_obj.get("diff_text") or "")[:1200]
            blocks.append(
                f'  <review_comment file="{c["file_path"]}" hunk="{c["hunk_id"]}" header="{c.get("hunk_header", "")}" line="{c.get("line_hint", 1)}">\n'
                f"    <diff_context>\n{diff_excerpt}\n    </diff_context>\n"
                f"    <reviewer_instruction>{c['body']}</reviewer_instruction>\n"
                f"  </review_comment>"
            )
        blocks.append("</patch_review_feedback>")
        tail = extra_note.strip() or (
            "Please revise the proposed changes to address every anchored review comment above "
            "and stage an updated patch proposal."
        )
        prompt = "\n".join(blocks) + "\n\n" + tail
        return {
            "proposal_id": proposal_id,
            "comment_count": len(comments),
            "prompt": prompt,
        }
