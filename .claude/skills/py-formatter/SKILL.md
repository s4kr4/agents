---
name: py-formatter
description: Python向けのフォーマット・リント設定ガイド。Ruff（フォーマット・リント・import整理）、mypy、uv、VSCode、Lefthook等の推奨設定を提供。プロジェクト固有の設定ファイルがない場合にこの設定を使用。
---

# Python Formatter & Linter Configuration

フォーマット・リント・import 整理は Ruff、型検査は mypy、依存の管理は uv で行う。

## ⚠️ 設定の優先順位

プロジェクト固有の設定（`pyproject.toml` の `[tool.ruff]`・`[tool.mypy]`、`ruff.toml`、`.ruff.toml` 等）がある場合はそれに従い、このスキルの設定は適用しない。

## 推奨設定 (pyproject.toml)

`uv add --dev ruff mypy` で開発依存に追加し、無いセクションだけを足す。

```toml
[tool.ruff]
line-length = 88

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B", "SIM"]

[tool.mypy]
warn_return_any = true
warn_unused_configs = true
disallow_untyped_defs = true
```

- 対象の Python の版は `project.requires-python` に書く。Ruff はそこから推論するため、`target-version` は書かない
- 実行は `uv run ruff format .`、`uv run ruff check --fix .`、`uv run mypy src/`

## VSCode設定

`.vscode/settings.json` が無い場合（拡張機能は `charliermarsh.ruff` と `ms-python.mypy-type-checker`）:

```json
{
  "[python]": {
    "editor.defaultFormatter": "charliermarsh.ruff",
    "editor.formatOnSave": true,
    "editor.codeActionsOnSave": {
      "source.fixAll.ruff": "explicit",
      "source.organizeImports.ruff": "explicit"
    }
  }
}
```

## Lefthook設定

`lefthook.yml` が無い場合:

```yaml
pre-commit:
  parallel: true
  commands:
    ruff:
      glob: "*.py"
      # --fix の結果を整形するため、並列にせず順に実行する
      run: uv run ruff check --fix {staged_files} && uv run ruff format {staged_files}
      stage_fixed: true
    mypy:
      glob: "*.py"
      run: uv run mypy {staged_files}

pre-push:
  commands:
    pytest:
      run: uv run pytest
```

フックの有効化（`lefthook install`）はユーザーに実行してもらう。
