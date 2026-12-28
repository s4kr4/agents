---
name: pnpm-hardening
description: pnpm の基本設定、モノレポ運用、依存 build script 制御、minimumReleaseAge などのサプライチェーン防御設定を設計・更新するときに使う。package.json、pnpm-workspace.yaml、.npmrc、lockfile を確認し、pnpm のバージョン制約を踏まえて安全な設定へ揃える。
---

# pnpm Hardening

pnpm 11 以降を前提に、既定から変える設定とその理由を示す。
最初に `packageManager` とルートの `pnpm-workspace.yaml` で版を確かめる。10 系なら、設定を足す前に版を上げるかをユーザーに確認する（既定値と設定キーが 11 で大きく変わったため）。

## 置き場所

- **`pnpm-workspace.yaml`**: pnpm の設定はすべてここに置く
- **ルートの `package.json`**: `packageManager` で版を固定する。`pnpm` フィールドは 11 以降読まれない
- **`.npmrc`**: 認証とレジストリだけを置く。11 以降、pnpm 固有の設定はここから読まれない

12 では、版を固定したプロジェクトの `pnpm-workspace.yaml` に未知のキーがあると `ERR_PNPM_UNRECOGNIZED_WORKSPACE_SETTINGS` で失敗する。版を上げるときは、廃止されたキーを先に消す。

## 推奨設定

```yaml
# 公開直後の版を避ける。既定も 1440 だが、明示すると minimumReleaseAgeStrict が有効になる
minimumReleaseAge: 1440

# 信頼の証跡が以前の版より弱くなった公開物を拒否する（既定は off）
trustPolicy: no-downgrade
# 古い公開物まで縛ると導入の手間が大きいため、直近 7 日に限る（単位は分）
trustPolicyIgnoreAfter: 10080

# node_modules が古い状態で script を実行しない（既定の install は自動で install する）
verifyDepsBeforeRun: error

# 固定した版と違う pnpm での実行をエラーにする（既定の download は固定した版を取得して実行する）
pmOnFail: error

# install script を許可する依存だけを列挙する
allowBuilds:
  esbuild: true
```

- `blockExoticSubdeps` と `strictDepBuilds` は 11 以降の既定が `true`。`false` に変えられていないことだけを確かめる
- `pmOnFail` は、端末ごとの版の差をなくすだけなら既定の `download` で足りる
- `allowBuilds` には、install のログで必要と確かめた依存だけを書く。`dangerouslyAllowAllBuilds` は使わない
- 依存の版に `latest` を指定しない。再現性が無く、差分の確認もできないため

## 10 系からの移行

| 廃止されたキー | 置き換え先 |
| --- | --- |
| `packageManagerStrictVersion: true` | `pmOnFail: error` |
| `packageManagerStrict: false` | `pmOnFail: warn` |
| `managePackageManagerVersions: false` | `pmOnFail: ignore` |
| `onlyBuiltDependencies` ほか build 許可のキー | `allowBuilds` |

## 変更後に確かめること

- `verifyDepsBeforeRun: error` では、install 前の `pnpm run` が失敗する。`pnpm run setup` のような script の中で `pnpm install` を呼ぶ構成は動かなくなるため、install を先に行う手順へ分け、README と CI も合わせる
- lockfile に意図しない更新が混ざっていない

## 参考

- 設定の一覧: https://pnpm.io/settings
- 11 の変更点: https://pnpm.io/blog/releases/11.0
- 12 の変更点: https://pnpm.io/blog/releases/12.0
