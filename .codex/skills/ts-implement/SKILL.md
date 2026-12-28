---
name: ts-implement
description: TypeScript実装のベストプラクティスとコーディング規約。型安全なコード、モダンな機能、エラーハンドリング、品質基準を提供。TypeScript実装、コーディング規約、型定義パターンが必要な時に参照。
---

# TypeScript 実装の規約

プロジェクトの規約と既存コードの書き方を優先し、決まっていない点に次を適用する。

## 型

- `any` と `as any` は使わない。型が決まらない値は `unknown` で受け、絞り込んでから使う
- 関数の引数と戻り値には型を明示する
- オブジェクトの形は `interface`、Union や型の組み合わせは `type` で定義する
- 非 null アサーション（`!`）は使わず、絞り込みで外す

## エラー処理

- 例外を包み直すときは `new Error(message, { cause: error })` とし、元の例外を失わない
- 外部から受け取る JSON（`response.json()` 等）は型を付けるだけで済ませず、信頼境界で検証する

## 文書

- エクスポートする関数には JSDoc を書く

## 関連スキル

- リント・整形の設定: `/ts-formatter`
- React: `/react-implement`
