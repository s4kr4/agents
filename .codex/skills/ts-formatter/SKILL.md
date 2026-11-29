---
name: ts-formatter
description: TypeScript/JavaScript向けのフォーマット・リント設定ガイド。プロジェクト固有の設定がない場合に、oxlintと@stylistic/eslint-pluginを組み合わせた設定（モノレポのルート共有設定パターンを含む）と、VSCode・Lefthookの推奨設定を提供。Use when user says "oxlint設定", "oxlintを導入", "ESLintからoxlintに移行", or "/ts-formatter".
---

# TypeScript/JavaScript Formatter & Linter Configuration

TypeScript/JavaScript向けのフォーマット・リント設定のリファレンスです。
リントはOxlint、フォーマットルールは`@stylistic/eslint-plugin`で提供します。

## ⚠️ 設定の優先順位

プロジェクト固有の設定ファイルが存在する場合は、それを優先して使用し、このスキルの設定は適用しない。

作業前に以下を確認する：

1. `oxlint.config.ts` が存在するか
2. `.eslintrc.*` / `eslint.config.*` が存在するか
3. `.prettierrc.*` が存在するか
4. `package.json` の `scripts` に `lint` / `format` があるか

## 既存設定の読み取り方

```json
// package.json の scripts 確認例
{
  "scripts": {
    "lint": "eslint src",        // → npm run lint で実行
    "lint:fix": "eslint --fix",  // → 自動修正
    "format": "prettier --write" // → フォーマット
  }
}
```

## Oxlint の導入

プロジェクト設定がない場合のみ、以下に従って設定を導入する。

### シングルパッケージ構成の場合

#### インストール

プロジェクトそれぞれのパッケージマネージャーでインストールする。

```bash
# npm
npm install --save-dev oxlint @stylistic/eslint-plugin
```

#### `package.json`

```json
{
  "scripts": {
    "lint": "oxlint",
    "lint:fix": "oxlint --fix"
  },
  "devDependencies": {
    "@stylistic/eslint-plugin": "^5.0.0",
    "oxlint": "latest"
  }
}
```

#### `oxlint.config.ts`

```typescript
import { defineConfig } from "oxlint";
import stylistic from "@stylistic/eslint-plugin";

export default defineConfig({
  categories: {
    correctness: "error",
    suspicious: "error",
  },
  plugins: [
    "eslint",
    "typescript",
    "oxc",
  ],
  env: {
    browser: true,
    node: true,
    es2022: true,
  },
  jsPlugins: [
    "@stylistic/eslint-plugin",
  ],
  rules: {
    "no-console": "off",
    "no-unused-vars": "error",
    "eqeqeq": "error",
    "no-var": "error",
    "prefer-const": "error",
    "typescript/consistent-type-imports": "error",
    "typescript/no-explicit-any": "error",
    "typescript/no-non-null-assertion": "error",
    "typescript/no-unnecessary-type-assertion": "error",

    ...stylistic.configs.customize({
      semi: true,
      quotes: "double",
    }).rules,
  },
});
```

### モノレポ構成の場合

#### インストール

プロジェクトルートで、プロジェクトそれぞれのパッケージマネージャーでインストールする。

```bash
# npm
npm install --save-dev oxlint @stylistic/eslint-plugin
```

#### `package.json`

**プロジェクトルート**

```json
{
  "scripts": {
    "lint": "oxlint",
    "lint:fix": "oxlint --fix"
  },
  "devDependencies": {
    "@stylistic/eslint-plugin": "^5.0.0",
    "oxlint": "latest"
  }
}
```

**サブパッケージ**

```json
{
  "scripts": {
    "lint": "oxlint",
    "lint:fix": "oxlint --fix"
  }
}
```

#### `oxlint.config.ts`

**プロジェクトルート**

```typescript
import { defineConfig } from "oxlint";
import stylistic from "@stylistic/eslint-plugin";

export default defineConfig({
  categories: {
    correctness: "error",
    suspicious: "error",
  },
  plugins: [
    "eslint",
    "typescript",
    "oxc",
  ],
  env: {
    browser: true,
    node: true,
    es2022: true,
  },
  jsPlugins: [
    "@stylistic/eslint-plugin",
  ],
  rules: {
    "no-console": "off",
    "no-unused-vars": "error",
    "eqeqeq": "error",
    "no-var": "error",
    "prefer-const": "error",
    "typescript/consistent-type-imports": "error",
    "typescript/no-explicit-any": "error",
    "typescript/no-non-null-assertion": "error",
    "typescript/no-unnecessary-type-assertion": "error",

    ...stylistic.configs.customize({
      semi: true,
      quotes: "double",
    }).rules,
  },
});
```

**サブパッケージ**

ルートを継承し、パッケージ固有のルールを追加

```typescript
import { defineConfig } from 'oxlint';
import common from '../../oxlint.config.ts';

export default defineConfig({
  extends: [common],
  rules: {
    'react/no-array-index-key': 'off', // パッケージ固有のルールを上書き・追加
  },
});
```

## VSCode設定

### 推奨設定 (.vscode/settings.json)

プロジェクトに `.vscode/settings.json` がない場合の推奨設定:

```json
{
  "editor.formatOnSave": true,
  "editor.codeActionsOnSave": {
    "source.fixAll": true
  }
}
```

## Lefthook設定

### インストール

```bash
# npm経由
npm install --save-dev @evilmartians/lefthook

# または直接インストール（推奨）
brew install lefthook  # macOS
scoop install lefthook  # Windows

# インストール後、フックを有効化
npx lefthook install
```

### 推奨設定 (lefthook.yml)

**プロジェクトに `lefthook.yml` がない場合のみ、以下の設定を使用**:

```yaml
pre-commit:
  parallel: true
  commands:
    # TypeScript/JavaScriptファイルのリント・フォーマット
    oxlint:
      glob: '*.{js,jsx,ts,tsx}'
      run: npx oxlint --fix {staged_files}
      stage_fixed: true
      fail_text: 'oxlintエラーを修正してください'

    # セキュリティチェック
    secrets:
      glob: '*'
      run: |
        if git diff --cached --name-only | xargs grep -l "API_KEY\|SECRET\|PASSWORD" > /dev/null; then
          echo "⚠️  警告: 秘密情報が含まれている可能性があります"
          exit 1
        fi

pre-push:
  parallel: false
  commands:
    # 型チェック
    typescript:
      run: npx tsc --noEmit

    # ユニットテスト
    jest:
      run: npm test -- --coverage --passWithNoTests
```

**Note**: `commit-msg` フックは基本的には不要です。ユーザーが明示的に要求した場合のみ設定を追加してください。

## 📚 参考リンク

- [oxlint公式ドキュメント](https://oxc.rs/docs/guide/usage/linter)
- [@stylistic/eslint-plugin](https://eslint.style/)
- [Lefthook](https://github.com/evilmartians/lefthook)
