---
name: linux-diag
description: Linux系OSのシステム不具合診断スキル。システムが遅い、応答しない、エラーが発生する等の問題調査時に使用。CPU、メモリ、ディスク、ネットワーク、プロセス、サービス、ログ、GPU/NVIDIA、グラフィック/xrdp、Docker/コンテナの診断コマンドと、過去の調査カルテの参照・保存方法を提供。
---

# Linux の不具合診断

## 進め方

1. **環境を見分ける**: `uname -r` に `microsoft` が含まれれば WSL2。それ以外は実機か仮想マシンとして扱う
2. **過去のカルテを探す**: 症状のキーワードで共有メモリを検索する（「調査カルテ」）
3. **全体の状態を見る**: `uptime`、`free -h`、`df -h`、`journalctl -p err -b -n 50 --no-pager`、`dmesg | tail -30`
4. **原因を絞る**: 分野ごとのコマンドは [COMMANDS.md](references/COMMANDS.md) を参照する

カルテの原因は、その機体での事例である。同じ症状でも、今回の機体で証拠を確かめてから原因と判断する。

## 実行できないコマンドの扱い

- `sudo` と `nc` は `permissions.deny` の対象なので実行しない。COMMANDS.md の `sudo` 付きのコマンドは、目的と影響を添えてユーザーに実行を頼む
- サービスの再起動や設定変更など、状態を変える操作もユーザーに確認してから行う
- ポートへの到達は `curl` か `timeout 3 bash -c '</dev/tcp/HOST/PORT'` で確かめる

## WSL2 の場合

- GPU は `/dev/dxg` を通して Windows 側のドライバーを使う。`/proc/driver/nvidia/version` とカーネルモジュール（`lsmod | grep nvidia`）が無いのは正常
- `nvidia-smi` は `/usr/lib/wsl/lib/` にある。ドライバーの更新は Windows 側で行う
- メモリと CPU の上限は、Windows 側の `.wslconfig` で決まる
- `wsl --shutdown` は、実行中のセッションとほかのディストリビューションもすべて止める。ユーザーに頼む前に、影響を伝える

## コンテナ内で GPU が使えない場合

`Failed to initialize NVML: Unknown Error` は、原因が複数ある。次の順に確かめる。

1. ホストの `nvidia-smi` が動くか。動かなければホスト側の問題
2. コンテナを作り直すと直るか。直るなら、`systemctl daemon-reload` などでコンテナの cgroup からデバイスの権限が失われた可能性が高い。恒久的な対策は [NVIDIA の資料](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/troubleshooting.html) を参照する
3. `Driver/library version mismatch` なら、ドライバーの更新後に古いカーネルモジュールが残っている
4. Persistence Mode が無効か。過去に 1 件、これが原因と判断した事例がある（カルテ `docker-gpu-persistence`）

## 調査カルテ（共有メモリ）

過去の調査事例は共有メモリで管理し、ローカルのファイルには保存しない。
検索は `mcp__hikidashi__search` に `scope: project`、`project_id: linux-diag` と症状のキーワードを渡す。

保存と更新は `hikidashi` スキルに従い、次の分類を使う。

- scope: `project`
- project ID: `linux-diag`
- memory type: `reference`
- entity type / ID: `project` / `linux-diag`
- key: カルテ名の kebab-case（例: `xrdp-drm-permission`）
- summary: 症状、環境、調査過程、根本原因、解決策、学んだことを含むカルテ本文

診断が終わったら、今後も再利用できる確認済みの知見だけを保存する。同じ key を使うと既存カルテの更新になるため、保存の前に検索して既存の内容を確かめる。
