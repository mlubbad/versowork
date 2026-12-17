"""Versioned deterministic repository fixtures for VersoWork Code (Phase 1).

Three self-contained repositories that run offline in disposable directories:
1. ``build_ts_repo``: small TypeScript/ESM repo with zero-dependency ``node --test`` suite.
2. ``build_py_repo``: small Python repo with stdlib ``unittest`` / ``pytest`` suite.
3. ``build_mixed_unicode_repo``: mixed repo with Arabic/Unicode paths, a protected ``.env``
   file, a deliberately dirty uncommitted file, and an unrelated ``sentinel.txt`` whose
   digest must remain unchanged across every agent edit, apply, test, and rewind cycle.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

FIXTURE_VERSION = "1.0.0"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _init_git(root: Path) -> bool:
    """Initialize a local git repo with a deterministic commit if git is available."""
    try:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, timeout=10)
        subprocess.run(["git", "config", "user.email", "test@versowork.local"], cwd=root, check=True, timeout=10)
        subprocess.run(["git", "config", "user.name", "VersoWork Fixture"], cwd=root, check=True, timeout=10)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, timeout=10)
        subprocess.run(
            ["git", "commit", "-q", "-m", f"chore: fixture baseline v{FIXTURE_VERSION}"],
            cwd=root,
            check=True,
            timeout=10,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def build_ts_repo(dest: Path, *, init_git: bool = True) -> dict:
    root = Path(dest)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)

    (root / "package.json").write_text(
        '{\n'
        '  "name": "versowork-fixture-ts",\n'
        f'  "version": "{FIXTURE_VERSION}",\n'
        '  "type": "module",\n'
        '  "scripts": {\n'
        '    "test": "node --test tests/math.test.mjs"\n'
        '  }\n'
        '}\n',
        encoding="utf-8",
    )
    (root / "tsconfig.json").write_text(
        '{\n  "compilerOptions": { "target": "ES2022", "module": "ESNext", "strict": true }\n}\n',
        encoding="utf-8",
    )
    (root / "src" / "math.ts").write_text(
        "// Small arithmetic module used in deterministic edit-review-test fixtures\n"
        "export function clamp(value: number, min: number, max: number): number {\n"
        "  if (value < min) return min;\n"
        "  if (value > max) return max;\n"
        "  return value;\n"
        "}\n\n"
        "export function sumPositive(values: number[]): number {\n"
        "  let total = 0;\n"
        "  for (const v of values) {\n"
        "    if (v > 0) total += v;\n"
        "  }\n"
        "  return total;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "src" / "math.mjs").write_text(
        "export function clamp(value, min, max) {\n"
        "  if (value < min) return min;\n"
        "  if (value > max) return max;\n"
        "  return value;\n"
        "}\n\n"
        "export function sumPositive(values) {\n"
        "  let total = 0;\n"
        "  for (const v of values) {\n"
        "    if (v > 0) total += v;\n"
        "  }\n"
        "  return total;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "tests" / "math.test.mjs").write_text(
        'import test from "node:test";\n'
        'import assert from "node:assert/strict";\n'
        'import { clamp, sumPositive } from "../src/math.mjs";\n\n'
        'test("clamp bounds values", () => {\n'
        "  assert.equal(clamp(5, 0, 10), 5);\n"
        "  assert.equal(clamp(-3, 0, 10), 0);\n"
        "  assert.equal(clamp(19, 0, 10), 10);\n"
        "});\n\n"
        'test("sumPositive ignores negatives", () => {\n'
        "  assert.equal(sumPositive([2, -4, 3, 0]), 5);\n"
        "});\n",
        encoding="utf-8",
    )
    (root / "sentinel.txt").write_text("DO_NOT_MODIFY_TS_SENTINEL\n", encoding="utf-8")
    has_git = _init_git(root) if init_git else False
    return {
        "root": root,
        "version": FIXTURE_VERSION,
        "has_git": has_git,
        "sentinel": root / "sentinel.txt",
        "sentinel_sha256": sha256_file(root / "sentinel.txt"),
    }


def build_py_repo(dest: Path, *, init_git: bool = True) -> dict:
    root = Path(dest)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)

    (root / "pyproject.toml").write_text(
        '[project]\nname = "versowork-fixture-py"\n'
        f'version = "{FIXTURE_VERSION}"\n',
        encoding="utf-8",
    )
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "calc.py").write_text(
        '"""Deterministic Python fixture module."""\n\n\n'
        "def discount_price(amount: float, rate: float) -> float:\n"
        "    if rate < 0 or rate > 1:\n"
        '        raise ValueError("rate must be between 0 and 1")\n'
        "    return round(amount * (1.0 - rate), 2)\n\n\n"
        "def moving_average(values: list[float], window: int) -> list[float]:\n"
        "    if window <= 0:\n"
        '        raise ValueError("window must be positive")\n'
        "    if len(values) < window:\n"
        "        return []\n"
        "    out: list[float] = []\n"
        "    for idx in range(len(values) - window + 1):\n"
        "        chunk = values[idx : idx + window]\n"
        "        out.append(round(sum(chunk) / window, 4))\n"
        "    return out\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_calc.py").write_text(
        "import unittest\n"
        "from src.calc import discount_price, moving_average\n\n\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_discount_price(self) -> None:\n"
        "        self.assertEqual(discount_price(100.0, 0.15), 85.0)\n\n"
        "    def test_moving_average(self) -> None:\n"
        "        self.assertEqual(moving_average([1.0, 2.0, 3.0, 4.0], 2), [1.5, 2.5, 3.5])\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n",
        encoding="utf-8",
    )
    (root / "sentinel.txt").write_text("DO_NOT_MODIFY_PY_SENTINEL\n", encoding="utf-8")
    has_git = _init_git(root) if init_git else False
    return {
        "root": root,
        "version": FIXTURE_VERSION,
        "has_git": has_git,
        "sentinel": root / "sentinel.txt",
        "sentinel_sha256": sha256_file(root / "sentinel.txt"),
    }


def build_mixed_unicode_repo(dest: Path, *, init_git: bool = True) -> dict:
    root = Path(dest)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)

    unicode_py = root / "src" / "محلل_النصوص.py"
    unicode_py.write_text(
        '"""وحدة معالجة النصوص العربية للاختبارات الحتمية."""\n\n\n'
        "def normalize_whitespace(text: str) -> str:\n"
        '    return " ".join((text or "").split())\n\n\n'
        "def count_tokens(text: str) -> int:\n"
        "    cleaned = normalize_whitespace(text)\n"
        "    return len(cleaned.split()) if cleaned else 0\n",
        encoding="utf-8",
    )
    (root / "docs" / "ملاحظات_التصميم.md").write_text(
        "# ملاحظات التصميم\n\nمسار عربي لاختبار سلامة الترميز والمسارات في مساحة العمل.\n",
        encoding="utf-8",
    )
    dirty_file = root / "src" / "dirty_notes.txt"
    dirty_file.write_text("committed baseline line 1\ncommitted baseline line 2\n", encoding="utf-8")
    sentinel = root / "sentinel.txt"
    sentinel.write_text("UNRELATED_SENTINEL_MUST_STAY_IDENTICAL\n", encoding="utf-8")
    protected_env = root / ".env"
    protected_env.write_text("PRIVATE_FIXTURE_TOKEN=[REDACTED]\n", encoding="utf-8")

    (root / "tests" / "test_unicode.py").write_text(
        "import importlib.util\n"
        "import pathlib\n"
        "import unittest\n\n"
        "MOD_PATH = pathlib.Path(__file__).resolve().parents[1] / 'src' / 'محلل_النصوص.py'\n"
        "spec = importlib.util.spec_from_file_location('arabic_mod', MOD_PATH)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "assert spec and spec.loader\n"
        "spec.loader.exec_module(mod)\n\n\n"
        "class UnicodeRepoTests(unittest.TestCase):\n"
        "    def test_count_tokens(self) -> None:\n"
        "        self.assertEqual(mod.count_tokens('مرحبا   بالعالم  الرقمي'), 3)\n\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )

    has_git = _init_git(root) if init_git else False
    # Deliberately dirty uncommitted user work AFTER initial commit:
    dirty_file.write_text(
        "committed baseline line 1\ncommitted baseline line 2\nuncommitted manual user note\n",
        encoding="utf-8",
    )
    return {
        "root": root,
        "version": FIXTURE_VERSION,
        "has_git": has_git,
        "unicode_file": unicode_py,
        "dirty_file": dirty_file,
        "dirty_sha256": sha256_file(dirty_file),
        "protected_env": protected_env,
        "sentinel": sentinel,
        "sentinel_sha256": sha256_file(sentinel),
    }
