# agora-next（試作）

AI エージェント（モジュールのフォルダー）を包んで、HTTP の MCP サーバーとして出すラッパー。
今の `../agora` とは別に動く。共有するものは無い。

## 決まり

- 会話のターンが終わるたびに、最終出力を**その会話を起こした相手（起動元）の `send`** で返す。
- 続きの会話に `send` しても起動元は変わらない。だから返事どうしのループは起きない。
- 起動元は、呼び手のラッパーが付けるヘッダー（`Agora-Url`、`Agora-Session`、`Agora-Name`。改善の対象から外すときは `Agora-Improve: off`）で分かる。LLM には見えない。無ければ新しい会話はエラーになる。

## 出るもの

| URL | 中身 |
|---|---|
| `/<module>/mcp` | モジュールの `tools.py` が並べたツール |
| `/<module>/dev/mcp` | `info`、`list_sessions`、`get_session`、`search_sessions` |

## モジュール

| ファイル | 中身 |
|---|---|
| `module.yaml` | `name`、`harness`（`codex`、`claude-code`）、`model`、`effort`、`description`、`agents`（ほかのラッパー：名前 → URL）、`mcps`（普通の MCP）、`env`、`permissions`（`allow`・`deny`）、`repository`（`info` がそのまま返す） |
| `AGENTS.md` | 指示。ほかのエージェントに頼むモジュールには「待つ間は何も書かずにターンを終える」と書く（書くと途中経過も起動元へ届き、起動元のターンが1回増える） |
| `skills/` | skill ごとのフォルダー |
| `tools.py` | 公開するツール。`send` も普通の関数 |
| `VERSION` | 版の文字列。配置する側（CD）が**最後に**書き換える。変わっていれば次のターンから新しい中身で、同じ会話を続ける。ラッパーは写しを取って使うので、配置の途中や壊れた版が混ざることはない。`harness` も変えてよい：前の会話は、それまでに届いた文と返した文を新しいハーネスに渡して続ける（途中の作業の記憶は渡らない） |

```python
from agora.tools import send, fork

def review(ctx, pr: str):
    """PR をレビューする"""
    return ctx.start(f"{pr} をレビューして")   # continue_、fork もある

tools = [send, fork, review]
```

返事を受け取りたいモジュールは `send` を並べておく。

## 動かす

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/agora examples/agora.yaml
.venv/bin/python -W ignore -m unittest discover -s tests
```

ハーネスごとのアダプタ（ACP）は別に入れて、`agora.yaml` の `harnesses` に書く：`codex` は `@agentclientprotocol/codex-acp`（2.13.0）、`claude-code` は `@agentclientprotocol/claude-agent-acp`（0.75.1）。ほかのハーネスを足すときは、`harness.py` に設定の作り方を書く。

モジュールは `deploy.sh <リポジトリ> <ブランチ> <パス> <置き場所>` で置く（`VERSION` は最後に書く）。動かしたまま置き換えてよい。

## CD

モジュールのリポジトリの GitHub Actions が、push のあとこのマシンのランナー（self-hosted runner、ラベル `agora`）で `$AGORA_DEPLOY <取り出したリポジトリ>` を実行する。中身は `cd.py`：

- 置いてあるモジュールのうち、`module.yaml` の `repository`（`url`・`branch`・`path`）がそのリポジトリとブランチのものだけを見て、変わったものだけを `deploy.sh` で置く。
- 置く前に読み込めるかを確かめる。壊れていれば前の版が残り、GitHub の実行結果が失敗になる。
- 新しいモジュールは、最初の1回だけ `deploy.sh` で置いて、`agora.yaml` に書く。
- 戻すときは GitHub で revert する。

`AGORA_DEPLOY` は、ランナーのフォルダーの `.env` に書く。このマシンでの置き場所を知っているのはそこだけで、リポジトリ側には書かない：

```sh
#!/bin/sh
exec <agora-next>/.venv/bin/python <agora-next>/cd.py "$1" <置き場所>/modules
```

設定は `examples/agora.yaml` を参照。状態は `~/.agora`（`state_dir`）に置く：`history/`（SQLite）、`sessions/`（ハーネスの HOME）、`workspaces/<module>-<session>`（既定の作業場所）。

## viewer

今の viewer（Open WebUI の fork）のブランチ `agora-next`（`~/src/agora-webui-next`）。`viewer/viewer.example.yaml` を写して見せたいラッパーの URL を並べ、`viewer/up.sh <その設定>` で起動すると、http://127.0.0.1:3011 に出る。今の viewer（3010）とは、コンテナもデータも別。

- 会話1つが1セッション。viewer 自身が `send` を持つ MCP を出していて、返事はそこへ届く。
- 履歴は写しを持たず、開くたびに各ラッパーの開発用 MCP から読む。

## Self-Improvement

`agora.yaml` に `improve:`（改善役の URL）を書くと、動きが止まって `quiet_minutes` 分たった会話のうち、まだ見てもらっていないものを、`every_minutes` 分ごとにまとめて改善役の `improve(module, dev_url, sessions)` に渡す。改善役の見本は `examples/improver`。

1. 改善役は `dev_url` の開発用 MCP で会話を読み、`info` の `repository` を clone し、直して push する。
2. CD が新しい版をフォルダーに置き、`VERSION` を書き換える。
3. 改善役の報告は `/<module>/improvement/mcp` に届き、見た会話の記録に `improvement` として残る（会話の相手には送らない）。

改善から生まれた会話は改善の対象にならない。会話の途中で `Agora-Improve: off` を付けて送ると、その会話も以後は対象から外れる。改善役と同じ URL のモジュールからは依頼しない。

## コードの分担（`src/agora`）

| ファイル | 役割 |
|---|---|
| `server.py`、`cli.py`、`config.py` | HTTP の口と、このマシンの設定 |
| `module.py`、`tools.py` | モジュールを読む。`tools.py` に書く関数が使うもの |
| `conversations.py`、`turn.py` | 会話を始める・続ける・分ける。1ターンの記録 |
| `wire.py`、`delivery.py` | ラッパーどうしの呼び出しとヘッダー。最終出力を順番どおり起動元へ届ける |
| `harness.py`、`acp.py` | ハーネスの起動と会話。ハーネスごとの違いはここだけ |
| `store.py`、`dev.py` | 履歴と、それを見る開発用 MCP |
| `improve.py` | 改善役への依頼と、報告の受け取り |

## まだ無いもの

- ラッパー自身と viewer の CD（`cd.py` が置くのはモジュールだけ）
- 改善が本当に良くなったかの確認（見本の改善役は、評価せずに main へ push する）
- 同時に動かす数の上限、ハーネスの組み込みツールを切る設定（今の agora にはある）
- 古い会話の HOME と作業場所の片付け
- `claude-code` で Claude のモデルは動かしていない（`gpt-*` を LiteLLM 経由で動かした）
- 認証（URL を知っていれば誰でも呼べる。既定では 127.0.0.1 だけで待つ）。コンテナは使わないので、エージェントはこのユーザーの権限で動く。
