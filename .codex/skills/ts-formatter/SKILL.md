---
name: ts-formatter
description: TypeScript/JavaScript向けのフォーマット・リント設定ガイド。プロジェクト固有の設定がない場合に、oxlintと@stylistic/eslint-pluginを組み合わせた設定（モノレポのルート共有設定パターンを含む）と、VSCode・Lefthookの推奨設定を提供。Use when user says "oxlint設定", "oxlintを導入", "ESLintからoxlintに移行", or "/ts-formatter".
---

# TypeScript/JavaScript Formatter & Linter Configuration

リントは Oxlint、フォーマットのルールは `@stylistic/eslint-plugin` で行う。

## ⚠️ 設定の優先順位

プロジェクト固有の設定がある場合はそれに従い、このスキルの設定は適用しない。作業前に次を確認する。

1. `.oxlintrc.json` / `.oxlintrc.jsonc` / `oxlint.config.ts` / `oxlint.config.mts`（1 ディレクトリに置けるのは 1 つだけ）
2. `.eslintrc.*` / `eslint.config.*`
3. `.prettierrc.*`
4. `package.json` の `scripts` の `lint` / `format`

## Oxlint の導入

プロジェクトのパッケージマネージャーで `oxlint` と `@stylistic/eslint-plugin` を開発依存に追加する。モノレポではルートに入れる。
`scripts` には `"lint": "oxlint"` と `"lint:fix": "oxlint --fix"` を置く。

### `oxlint.config.ts`（単一パッケージ、またはモノレポのルート）

Node.js 22.18 以上か 24 以上が要る。満たさない場合は `.oxlintrc.json` で書く。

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

    ...stylistic.configs.customize({
      semi: true,
      quotes: "double",
    }).rules,
  },
});
```

型情報が要るルール（`typescript/no-floating-promises` 等）は、この設定だけでは働かない。使う場合は[公式の手順](https://oxc.rs/docs/guide/usage/linter/type-aware)に従い、追加のパッケージとルート設定の `options.typeAware` を足す。

### サブパッケージ

ルートを継承し、パッケージ固有のルールを足す。

```typescript
import { defineConfig } from "oxlint";
import common from "../../oxlint.config.ts";

export default defineConfig({
  extends: [common],
  // ルートの一覧に足すものだけを書く。省略すると既定のプラグインが加わるため、足すものが無ければ [] にする
  plugins: ["react"],
  // 公式が挙げる継承対象は rules・plugins・overrides だけなので、env は書き直す
  env: {
    browser: true,
    es2022: true,
  },
  rules: {
    "react/no-array-index-key": "error",
  },
});
```

`jsPlugins` と `categories` が継承されるかは公式に書かれていない。導入時に、サブパッケージで `@stylistic` の違反が検出されることを確かめる。

## VSCode設定

`.vscode/settings.json` が無い場合:

```json
{
  "editor.formatOnSave": true,
  "editor.codeActionsOnSave": {
    "source.fixAll.oxc": "explicit"
  }
}
```

## Lefthook設定

`lefthook.yml` が無い場合:

```yaml
pre-commit:
  commands:
    oxlint:
      glob: "*.{js,jsx,ts,tsx}"
      run: npx oxlint --fix {staged_files}
      stage_fixed: true

pre-push:
  commands:
    typescript:
      run: npx tsc --noEmit
```

- npm で入れる場合のパッケージ名は `lefthook`。フックの有効化（`lefthook install`）はユーザーに実行してもらう
- `commit-msg` フックは、ユーザーが明示的に求めた場合だけ足す
