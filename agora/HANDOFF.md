# 引き継ぎメモ（agora、旧 harness-broker）

Claude アプリのセッションで作った v0.1 を、Claude Code で続けるためのメモです。

## 目的

ハーネス（Claude Code、Codex など）を抽象化し、次のことを MCP 経由でできるようにする。

- プロファイルからセッションを起動する
- セッション同士で送受信する（別のマシンにいるセッションとも）

プロファイルから生まれるセッションは隔離コンテナで動かし、ホストやプロジェクトの設定・skill を読ませない（再現性のため）。実行履歴は送信原文まで残す。

v0.6 からは、セッションを「人」、マシンごとのデーモンを「場所」として扱う。中心のハブは置かない。

仕様書（ドラフト。v0.4 で一から書き直し、v0.6 で人と場所の構成にした）：https://claude.ai/code/artifact/8941d9d5-a033-44a9-8457-579be8a8a514

## 現状

- 実装は `src/hbroker/` にあり、構成と使い方は README.md のとおり。
- テストは `cd tests && python3 -m unittest test_units test_e2e test_places` で、86 件すべて通る（v0.7.0 時点）。
- Docker の通しテスト（`tests/test_docker.py`、手順は README）の 3 件も通る。確認できたのは次の点。
  - エージェントが uid 10001・ケーパビリティなし・マウントなしで動く
  - ワークスペースから設定ファイルが除去されている
  - コンテナからブリッジ経由でブローカーに接続できる
  - 終了時に記録を回収し、コンテナを削除する
  - コンテナで動いているセッションをクローンでき、記憶とワークスペースを引き継ぐ
- テストはすべて偽の ACP エージェント（`tests/fake_acp_agent.py`）で行った。本物の Claude Code・Codex ではまだ動かしていない。

## 決めたこと

- **言語は Python**：作成環境から npm と PyPI に接続できなかったため。依存は pyyaml、pydantic、starlette、uvicorn。
- **ブローカーは自前の薄い実装**：repowire・clawtool などは土台にしていない。ACP と MCP の上に作っている。
- **MCP ブリッジ（`bridge.py`）は標準ライブラリだけで自作**：Claude Code Channels の通知（`notifications/claude/channel`）を任意のタイミングで送るため。公式 MCP SDK のクライアントで動作確認済み。
- **ワークスペースはホスト側で作る**：固定コミットから clone し、設定ファイルを除去してから tar でコンテナに `docker cp` する。ホストのディレクトリはマウントしない。
- **配送の方式**：v0.3 で作り直した（下記）。
- **履歴の閲覧権限**：v0.6 から誰でも誰の履歴でも読める（考えは開かれている）。v0.5 までは、セッションが読めるのは自分・自分が起動したセッション・参加したスレッドだけだった。
- **待ち受け先**：docker ランナーでは、場所は 127.0.0.1 と `hb-net` のゲートウェイ IP の両方で待ち受ける。別のマシンから届かせるには `listen_host` を開ける。

## v0.31.0（2026-12-07）：モデルへの道はゲートウェイだけ、sessions を分割

ユーザーの依頼：色々変えたので、合理的でシンプルな形に整える。ハーネスは 4 つとも残す（Q1 は C）。Codex 前提の作りにはしない（全モジュールを Codex で動かすのは今の方針で、構造はハーネスに依らない）。

- **agora 自身のログインを削除**：`logins.py`、`agora codex-login`、設定の `codex_login_dir`、runtimes の `login` を消した。ChatGPT のプランは LiteLLM の `chatgpt/` 経路（ログインは LiteLLM が持つ）で使う。モデルへの道がゲートウェイ 1 本になり、料金・記録・viewer の手順がどのハーネスでも同じ所に集まる。`gateway.uses_gateway(harness)` は「agora がゲートウェイに向けられるハーネスか」だけを見る。
- **`sessions.py`（1353 行）をパッケージ `sessions/` に分けた**（動きは変えない、移しただけ）：`base.py`（エラー、`Session`、定数）、`launch.py`（`Launching`：誕生、クローン、体の起動・眠り・目覚め、ターン）、`mail.py`（`Mailing`：send・配送・receive）、`manager.py`（`SessionManager(Launching, Mailing)`：状態、状況、費用、終了）。外から使う名前は `agora.sessions` から今までどおり import できる。
- 使っていない import を片付けた（pyflakes がきれい）。
- テスト：96 件中、既知の `mcp` 未導入の 1 件を除いて通る（ログインのテスト 5 件を消し、Codex の設定を見るテスト 1 件に置き換えた）。

## v0.30.0（2026-12-07）：Codex を LLM ゲートウェイ経由で動かす（ChatGPT のプラン）、effort

ユーザーの依頼：API の従量課金をやめてサブスクで動かしたい。Claude のサブスクは、agora がログインを仲介する形になるため使わない（v0.9.0 の規約の確認）。ChatGPT のプランを LiteLLM の `chatgpt/` 経路（ログインは LiteLLM が 1 つ持つ、デバイス認証）で使い、ハーネスは Codex にする（「ごめんやっぱpiじゃなくていいや。codexにして。」）。

- **Codex をゲートウェイ経由に**：`gateway.HARNESS_ENV["codex"]`。Codex の `config.toml` に `model_provider = "agora"`（`base_url` = ゲートウェイの `/v1`、`env_key = "AGORA_LLM_KEY"`、`wire_api = "responses"`）を書き、`shell_environment_policy.exclude` で鍵をシェルのツールに渡さない。`runtime.login: chatgpt`（agora 自身の ChatGPT ログイン）のときはゲートウェイを通さない（`gateway.uses_gateway`）。
- **effort**：モジュールの runtimes の項目に `effort`（ハーネスの言葉。Codex は low・medium・high・xhigh・max）。Codex は `model_reasoning_effort` に書く。pi では今は使わない。
- **コンテナの中では Codex のサンドボックスを使わない**：bubblewrap はコンテナで名前空間を作れず、コマンドが毎回失敗して権限昇格を求めていた。コンテナ自体が境界なので、Docker ランナー（`Runner.contained`）では `INITIAL_AGENT_MODE=agent-full-access`。ローカルランナーでは従来どおり `workspace-write`。`permissions.mode: deny` は `read-only`。
- `images/codex/Dockerfile` の codex-acp の既定を 2.13.0 にした（gpt-6.2 の情報を持つ Codex）。
- ゲートウェイの記録：Codex は呼び出しにターンの traceparent を付けられないので、LLM の span はターンの trace の下に入らない。viewer は鍵の別名（`agora-<セッション id>`）で探す。
- 確かめたこと：generalist（gpt-6.2-sol）で ls と uname を実行して返事（2 回目はサンドボックスのエラーなし）。LiteLLM の記録は費用 0、鍵の別名つき。
- テスト：108 件中、既知の `mcp` 未導入の 1 件を除いて通る。

## v0.29.1（2026-12-07）：Windows で local runner を動かす、span に場所を書く

- local runner が Windows でモジュールを起動できなかった。子プロセスに渡す環境変数が PATH などだけで、`SYSTEMROOT` がないと node が暗号の初期化で止まる。Windows では `SYSTEMROOT`・`WINDIR`・`COMSPEC`・`PATHEXT` などを渡すようにした。Windows（場所 magnate2022、uv で入れた agora、npm で入れた pi）で、モジュールを起動して返事を受け取るまで確かめた。ユーザー：「いれてよい」。
- 場所どうしをつなぐ試験（WSL の中の 2 つ目の場所、Windows の場所）は、両方向の起動と返事まで動いた。`peers` を別々のプロセス（同じマシンの WSL と Windows）で確かめたのはこれが初めて。
- すべての span に `agora.place`（そのセッションが住む場所）を書くようにした。いままでは OpenTelemetry の resource にしかなく、Phoenix の SQL からは見えなかった。複数の場所が同じ Phoenix に送ると、どの場所のセッションか見分けられなかった（会話画面のタスク同期が、ほかの場所のセッションを取り込んだ）。ユーザー：「いいよ」。

## v0.29.0（2026-12-07）：作業場所はホストのディレクトリだけにし、子は親と同じ場所で作業する

- `spawn` の `workspace` は `{path}` だけにした。そのセッションだけの取り出し（`{repo, ref}`）と、省略したときの空の作業場所をなくした。`repo`・`ref` を渡すと、理由つきで断る。ユーザー：「私はコンテナは作業場所の干渉については特に問題視してないため、ターミナルなどの環境だけ独立していれば良い」「リポジトリをクロンする機能みたいなのも頼んだ覚えがない」。コンテナは環境を分けるためだけに使う。
- きっかけ：orchestrator の試験で、generalist に `{repo, ref}` を渡したため変更が generalist のセッションの中にだけ残り、終了と一緒に消えた（s-ce84d5bcaba13628）。作業場所なしで起動した orchestrator は、自分の作業場所を子に渡せなかった（s-5944cabc48220379）。
- セッションが `workspace` を省略すると、呼んだセッションと同じディレクトリで作業する（ユーザー：「原則親の作業場所と同じ場所にするにすれば良い」）。operator（とホストで登録したセッション）は必ず渡す（作業場所は人がタスクごとに決める）。別の場所への spawn は、その場所のホストのディレクトリを渡せるようにし、省略は断る。
- clone は同じディレクトリで作業する（写さない）。終わったときにコンテナから作業場所を書き戻す処理と、固定コミットからの clone（`prepare_workspace`）は使われなくなった（ランナーの bundle の作業場所の扱いは残っているが通らない）。
- テスト：fixture の既定の作業場所を、テスト用リポジトリを clone したディレクトリにした。`cd tests && python3 -m unittest test_units test_e2e test_places` は 103 件中 102 件通る（落ちる 1 件は venv に `mcp` パッケージがないためで、変更前から）。Docker のテストはテスト用イメージがなく流していない。
- 以前に起動して眠っているセッションのうち、作業場所を持たないものは、子に作業場所を渡せない（省略すると断る）。場所の再起動で失われるので、実際には残らない。

## v0.28.0（2026-12-01）：起動の深さの上限をなくす

- 場所の `max_spawn_depth` とモジュールの `limits.maxSpawnDepth` を外し、spawn の深さで断る仕組み（`spawn_budget`）をなくした。improver（深さ 1）→ module-authoring（深さ 2）→ github（深さ 3）の改善の流れが、場所の `max_spawn_depth: 2` で「no spawn depth left」になり、鍵を受け取れず push と PR まで届かなかった。ユーザー：「全てのモジュールの maxdepth を撤廃すること」。
- 以前の設定・モジュールに書いてある `max_spawn_depth`・`maxSpawnDepth` は読んで無視する（登録済みのモジュールの版を壊さないため）。数の歯止めは `max_sessions` と `maxConcurrent` だけ。
- session の `depth` は記録として残す。他の場所へ渡す caller の `budget` は送らない（受け取っても使わない）。
- fingerprint の対象から limits の深さが消えるので、同じモジュールでも fingerprint は変わる。

## v0.27.0（2026-11-30）：指定されたディレクトリをそのまま作業場所にする

- `spawn` の `workspace` に `{path}` を足した。既存のディレクトリを渡すと、セッションはそこで直接作業する（コピーしない）。同じディレクトリを渡されたセッションどうし、同じファイルを見て変える。必要者の指摘：「作業場所を指定して起動されたらそこを作業場所とするようにしてね」。これまでの「ホストのディレクトリを一切マウントしない」は、私の独断で決めていたもので、必要者の意図と違った。
- operator（とホストで登録したセッション）はホストの絶対パスを、セッションは自分の作業場所かその中のディレクトリを、自分から見えるパスで渡す。自分の作業場所の外は渡せない。`{repo, ref}` で起動したセッションは、渡せるディレクトリを持たない。
- docker：そのディレクトリをコンテナの中の同じパスにバインドマウントし（最初は `/workspace` にしたが、コンテナの中で作った git の worktree がホストから壊れて見えた。この環境の git は 2.43・2.39 で、worktree を相対パスで記録できない）、エージェントはディレクトリの持ち主の uid/gid で動く（entrypoint が `AGORA_WORKSPACE_MOUNTED` を見て決める。イメージの作り直しが要る）。`docker exec`（秘密を置く、ファイルを読む）も同じ uid。終わったときの書き戻しはしない（ホストにあるため）。
- clone は同じディレクトリを共有する（コピーしない）。`session.workspace` には path と、git なら HEAD と変更の有無を残す。
- 実機：generalist（pi）を `/home/user/agora-run/workspace/modules`（uid 1000）で起動し、書いたファイルがホストに uid 1000 で残ることを確かめた。
- `tests/docker/Dockerfile` は `src/agora/bridge.py`（もうない）を写そうとしていて、作れない。今回追加した docker のテストはそのため流せていない（前からの問題）。

## v0.26.0（2026-11-29）：時間でセッションを終わらせず、眠らせて起こす

- `maxRuntimeMinutes`（既定 60 分で終わらせる）を外した。レビューを待つ実装者のセッションのように、人や他のセッションを待つあいだに 60 分で消され、作業と会話を失っていた。ユーザー：「そもそも自動で止めるという仕組みがいらない。…60分依頼がなければ自動でコンテナをとめるみたいなのはあってもいいが、それ以降にまたそのセッションに依頼が来たときは、コンテナを立ち上げて同じセッションに続きを送れるようにする。それはagoraの仕事。」
- 場所の設定 `idle_stop_minutes`（既定 60）：その時間、何も届かず未読もない idle のセッションは `asleep` になる（コンテナを docker stop、ACP を閉じる、費用を読む）。メッセージが届くと `_wake`：同じコンテナを docker start し、ACP を張り直して `session/load` で会話を続ける。再開できなければ新しい会話で起きる（`session.error` stage=resume を残す）。記録：`session.sleep`・`session.wake`。`asleep` は live（宛先として有効）で、`quiet()` は真、`max_sessions`・`maxConcurrent` には数えない。`give_secret` の宛先が眠っていれば起こしてから渡す。
- ランナーに `resume`（`can_resume`）。docker は止めたコンテナを再び attach して起動（entrypoint は bundle を最初の起動でだけ展開するので、ファイルはそのまま）。local はプロセスを同じ引数で起動し直す。
- agora-pi 0.3.0：会話を `AGORA_PI_SESSIONS_DIR`（`~/.agora/pi/sessions`）に保存し、`session/load` に対応（`loadSession: true`）。会話の id は pi のセッション id。pi の会話も `clone` できるようになった。
- Codex のログイン確認は「残り 30 分以上」だけにした（起こすときにトークンは入れ替えない）。
- テスト：`test_an_idle_session_sleeps_and_a_message_wakes_it_with_its_memory`。実機：generalist（pi）に合言葉を覚えさせ、1 分で眠らせ、起こして聞くと答えた。

## v0.25.0（2026-11-28）：予算の仕組みを外し、終わったセッションの作業場所を残す

- 予算（v0.23 の `budget_usd`・`maxBudgetUsd`）を外した。module-authoring に予算 $3 で 3 モジュールの変更を頼んだら、$3.30 で止められ、返事もパッチも返せずに終わった（払った分が丸ごと無駄、作業場所も消えて振り返れない）。ユーザー：「予算という仕組み自体に無理があるのでは？」。モジュールに予算の文脈を入れない方針（思考の費用が増える）とは両立せず、残るのは黙って止めることだけなので、外す案（A）をユーザーが選んだ。費用は list_modules の cost_record と、改善役が実績から外れたセッションを拾う流れで下げる。暴走の歯止めは LiteLLM 全体の上限（場所の設定）。
- `keep_bundles` の既定を true にした。ユーザー：「なんで作業場所ごと消すのが良いと思った。振り返りできなくなるでしょ」。終わり方によらず、プロセスは消し、作業場所のファイルは残す。

## v0.24.0（2026-11-27）：list_modules に費用の実績（cost_record）

- ユーザー：予算の判断はモジュールに持たせず（予算を考える分だけ思考の費用が増える）、「実行結果などから、モジュールの平均コストとか、コストに関する情報を作成して、それを参照できるようにしたら面白い」。agora が起動前の警告や途中の予測をする案は「agora は余計なことをしない」「起動するやつが判断すればいい」で退けられた。10 割で止める（v0.23）は残す。
- セッションの費用を状態（SQLite の sessions.cost_usd）に残し、list_modules がモジュールごとに、版ごとと全部の版の、セッション数・費用（自分と起動したセッションの合計）と動いていた時間（busy_seconds。起動から終了までだと、仕事のあと放置されたセッションが何十時間にもなるため）の中央値と 90 パーセンタイルを返す。テスト：`test_each_session_gets_its_own_virtual_key` の後半。

## v0.23.1（2026-11-27）：鍵にゲートウェイの上限を付けるのをやめた

- v0.23.0 では鍵に残りの予算を LiteLLM の `max_budget` として付けた。LiteLLM は呼び出しごとに最悪の場合の費用を予約する（budget reservation）ので、予算 $1.5 の評価が、使った額 $0.15・$0.54 の時点で「Budget has been exceeded」で断られ、返事を送る前に止まった。予算は agora の約 10 秒ごとの確認だけで守る（確認の合間の数回分は超えうる）。

## v0.23.0（2026-11-27）：予算（budget_usd・maxBudgetUsd）

- 改善の 1 周で、1 行の指示の変更に 36 回の比較を流し $17 かかった。ユーザー：「テスト回しすぎ。お金いくらあっても足りない」。手順（試行・改善役の予算の決まり）だけではモデルが守らないことがあるので、agora の側でも止める案（E）をユーザーが選んだ。
- spawn の `budget_usd`、plugin.json の `limits.maxBudgetUsd`。セッションと、それが起動したセッション全部の費用の合計（LiteLLM の鍵ごとの spend の和）が予算に達したら、全員を終わらせる。約 10 秒ごとに確かめる（`SessionManager.check_budgets`）。鍵には残りの予算を `max_budget` として付け、確認の合間の使い過ぎも防ぐ。
- 予算は入れ子にできる（改善役 $5 の中で試行 $2 など）。別の場所で起動したセッションは、その場所の予算で数える（親の予算の合計には入らない）。
- テスト：`test_a_budget_ends_the_session_and_everyone_it_started`。

## v0.22.1（2026-11-26）：history が Phoenix との接続を張り直せるようにした

- Phoenix の MCP の接続（セッション）が切れると、history は張り直しを試みていたが、挨拶（initialize）に切れた古い接続の番号（Mcp-Session-Id）を付けて送っていたため、Phoenix に毎回「Session not found」（404）で断られ、daemon を再起動するまで history が使えなかった。挨拶の前に古い番号を捨てるようにした。テスト：`HistoryReconnectTests`。

## v0.22.0（2026-11-24）：give_secret（秘密のファイルを別のセッションに渡す）

- GitHub 係を「GitHub App の鍵を発行して渡す係」にするため（ユーザー：判断せず渡すのが仕事、悪用は記録で分かればよい）。鍵をメッセージで渡すと値が記録（Phoenix）と GitHub 係自身の LLM の会話に残るので、ユーザーが「agora 経由で相手のコンテナに置く」案を選んだ。
- ツールは値ではなくファイルの場所を受け取る。agora が渡す側の体からファイルを読み（docker exec で agent として cat）、相手の `~/.agora/secrets/<name>`（0600）に書く。値は store の秘密に登録して以降の記録から伏せ、`secret.give` に渡した側・相手・名前・置き場所・バイト数を残す。渡す側は鍵を発行してファイルに書くだけで、値を LLM に読ませずに済む。
- 動いているコンテナの環境変数は書き換えられないので、ファイルにした。GitHub App の鍵の有効期限は 1 時間固定（延長できない）。ユーザー：「1時間でいいや」。

## v0.21.0（2026-11-24）：起動の深さの既定を 10 に

- モジュールの `maxSpawnDepth` の既定（1）と場所の `max_spawn_depth` の既定（2）が、改善の流れ（世話役 → module-authoring → 試行 → 対象）より浅く、モジュールごとに深さを書き足していた。ユーザー：「両方10にしといて」。

## v0.20.0（2026-11-23）：status の費用は LiteLLM から

- status の `usage` はハーネスの ACP `usage_update` をそのまま返していたが、agora-pi は送らないので pi のモジュールでは null だった（experiment の評価で、自分の費用を取れなかった）。ユーザーが案 A（LiteLLM から取る）を選択。
- status は `cost_usd` を返す。セッションの仮想鍵の spend を LiteLLM の `/key/info` から読み、終わるときは鍵を消す前に読んで残す。ハーネスの `usage_update` は使わない。

## v0.19.0（2026-11-23）：絶対パスのカスタムモジュール、同時起動の既定 20

- `module_workspace_path` に、呼んだセッションから見た絶対パス（作業場所の中）を受け付けるようにした。experiment の評価で、3 ケースとも `/workspace/...` を断られてから相対パスで指定し直していた（ユーザー：「絶対パスは受け付けるようにしたい」）。
- 同時起動の既定を 20 にした（モジュールの `maxConcurrent` と場所の `max_sessions`）。experiment が 12 セッションを一度に起動して上限 4 に当たった。ユーザー：「同時起動は一旦20までにしといて」。上限はモジュールの手順には書かない（agora の設定次第で変わるため）。

## v0.18.0（2026-11-23）：作業場所のファイルを消さない、モジュールの Dockerfile

- 作業場所からハーネスの指示や設定のファイルを消すのをやめた（ユーザー：「ファイルを消すというのは行儀が悪い」「設定でどうにかするように」）。`workspace.strip` と `strip_tree` は削除。代わりに各ハーネスの設定で読ませない。
  - Claude Code：claude-agent-acp 0.75.1 は `settingSources: ["user", "project", "local"]` を既定にし、`_meta.claudeCode.options` で上書きできる（`dist/acp-agent.js` で確認）。`["user"]` だけにする。user は agora が書く `CLAUDE_CONFIG_DIR`。
  - Codex：`project_doc_max_bytes = 0` を常に書く（モジュールの指示は `CODEX_HOME/AGENTS.md` で、project doc ではない）。作業場所の `.agents/skills` を止める設定は見つけていない。
  - OpenCode 2.3.0：`OPENCODE_DISABLE_PROJECT_CONFIG` で作業場所の AGENTS.md と設定は読まない（バイナリで確認）。read ツールがファイルのあるディレクトリの AGENTS.md を足す処理は、設定で止められない。
  - いずれも実機では未確認。
- モジュールが実行に要る環境を `Dockerfile`（plugin.json の隣、`ARG BASE` / `FROM ${BASE}`）で宣言できるようにした（ユーザーが案 b を選択。パッケージ一覧の宣言より自由度が高い）。docker ランナーがハーネスのイメージの上にビルドし、ハーネスのイメージとモジュールのファイルのハッシュでタグを付けて使い回す。ローカルランナーは断る。
- `FROM` はイメージ ID を受け付けない（BuildKit が docker.io から取りに行く）ので、BASE にはハーネスのイメージの名前を渡し、ID はタグのハッシュに使う。場所の `build_args`（プロキシなど）もモジュールのビルドに渡す。
- 実際の docker で、module-authoring の Dockerfile（PyYAML 6.0.2）を pi のイメージの上にビルドし、中で `tools/check_modules.py` が動くことを確認した。
- テスト 99 件（偽の docker で、モジュールのイメージのビルドを確認）。

## v0.17.0（2026-11-23）：取り除くファイルはハーネスが決める

- module-authoring の評価で、モノレポの作業場所から各モジュールの `AGENTS.md` が取り除かれる問題が出た。取り除く理由は、ハーネスが作業場所の指示ファイルを勝手に読むのを防ぐため。agora-pi は渡したものしか読まないので、pi では何も取り除かない（ユーザーが「ハーネスごとに決める」を選択）。`workspace.strip` を省くとハーネスの既定、明示すればその一覧。

## v0.16.0（2026-11-23）：作業場所のモジュールを起動する（カスタムモジュール）

- `spawn` に `module_workspace_path` を足した。呼んだセッション自身の作業場所にあるモジュールを、その時点の中身で写し取って起動する。module-authoring は鍵を持たず push しないので、作りかけのモジュールを返す前に確かめるため。ユーザーの言葉：「そういう機能もagoraに必要だと思う。いわゆるカスタムモジュールの起動みたいなシステム。足そう。」
- 写しは `<state_dir>/custom-modules/` に置く。起動条件（spawnableBy など）は、そのモジュール自身の plugin.json に従う。`module`・`module_ref`・`module_path`・`place` とは一緒に使えない。

## v0.15.0（2026-11-23）：登録済みのリポジトリの別のパスを起動する

- `spawn` に `module_path` を足した。`module` に登録済みのモジュール（リポジトリから登録したもの）を指定すると、そのリポジトリの別のパスにあるモジュールを起動する。`module_ref` と組み合わせれば、そのコミットで。モノレポ（ysgrProgramming/modules）で、module-authoring が作ったばかりの未登録のモジュールを確かめるため（ユーザーが「agora の spawn で、登録済みのリポジトリの中の別のパスも起動できるようにする」を選択）。

## v0.14.0（2026-11-23）：ターンごとに1つのトレース

- ユーザーの報告：「phoenixのセッションをチャット形式で見れたが、肝心のチャット文面が--って感じで表示されない。」Phoenix のセッションの画面は各トレースの一番上の入力・出力を並べるが、agora はセッション全体を1つのトレース（一番上が入出力のない invoke_agent）にしていた。
- 各ターンを一番上（`turn <モジュール>`）にし、入力・出力を持たせた。セッションのスパンはやめ、モジュール・版・モデル・ハーネスは各スパンの属性に、spawn の親子は `agora.parent` にした。ターンの外の出来事は、それだけで1つのトレースにし、`input.value` に出来事の名前を入れた。caller → romaji が1本の木では見えなくなる代わりに、会話として見える（ユーザーが選択）。

## v0.13.0（2026-11-22）：履歴は OpenTelemetry で Phoenix に、agora は状態だけ

- 合意（全体像図 https://claude.ai/artifact/ENQia4VgaNUKAYT4mqj838）：
  - agora は履歴を持たない。持つのは受信箱とセッションの表だけ。出来事（session.*、message.* など）は1件ずつ短いスパンにして OpenTelemetry で Phoenix に送る。ユーザーの言葉：「二重記録のように見える」。
  - ACP のフレームとツール呼び出しのスパンはやめた（会話とツール呼び出しは LiteLLM の記録が正本）。終了時のハーネスの記録の回収もやめた（clone のための回収は残す）。
  - `history` ツールは、agora が Phoenix の MCP にクライアントとしてつなぎ、読み取り専用の SQL（describeSqlSchema、executeSql）だけを中継する（`src/agora/history.py`、設定は `telemetry.phoenix_mcp_url`）。Phoenix 21.1 の MCP はツールを codemode 風に隠し、中に約130個（削除、ユーザーや API キーの管理、LLM の呼び出しを含む）を持つので、そのまま渡さない。ユーザーの言葉：「phoenixを使うのはagoraの決定のため、ユーザに直接phoenixに問い合わせさせるよりもagoraが中継するのが筋」。
  - 人が見るのは Phoenix の画面。
  - LiteLLM は `arize_phoenix` のコールバック（`LITELLM_OTEL_V2=true`、`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=span_only`。既定では会話の中身を送らない）。
- LLM の呼び出しをターンにつなぐ：agora が `session/prompt` の `_meta.traceparent` にターンの印を入れ、agora-pi が LLM へのリクエストのヘッダーに付ける。LiteLLM はそれを親にする。実 API で、caller → romaji の木の中に LLM の呼び出しが入ることを確認した。
- 残っているノイズ：LiteLLM の DB 操作（`postgres.*`）と管理 API（`POST /key/generate`）のスパンも Phoenix に届く（`LITELLM_OTEL_EXCLUDED_SERVICES=postgres` でも認証時のものは残る）。`api.call`（agora が受けたツール呼び出し）は、LLM の記録と一部重なる。

## 2026-11-21：pi と Claude Code の比較（romaji の評価ケース 9 件 × 3 回、Haiku 5.5）

| | 機械的な不合格 | 1 回（9 件）の費用 | 1 回の入力トークン | 呼び出し |
|---|---|---|---|---|
| Claude Code | 2 / 27 | 平均 $0.0154 | 約 64 万 | 25〜27 |
| pi（agora-pi） | 1 / 27 | 平均 $0.0025 | 約 4 万 | 17 |

- 不合格はどちらも同じケース（`gakkou ni ikimast` の `ikimast` を「行きmast」に直してしまう）で、ハーネスより モデル側の揺れに見える。ほかの 8 件は 6 回とも同じ出力。
- Claude Code は会話の最初に、ツールなしの補助的な呼び出しをする（呼び出し数が多いのはそのため）。
- romaji の `evaluations/run_examples.py` を `/mcp` に合わせた（romaji-converter の task/agora、v0.12 の変更で動かなくなっていた）。

## v0.12.0（2026-11-21）：場所が MCP を HTTP で直接話す

- これまでは、セッションごとに stdio の MCP サーバー（`bridge.py`）を起動し、それが独自の HTTP API（`/api/tools/<tool>`）で daemon に転送していた。v0.1 からの設計を引き継いでいたもので、理由は Claude Code の Channels（押し込み）と、どのハーネスでも stdio なら動くことだった。ユーザーの反応：「めちゃくちゃバカな作りに見える。切り替えで。」
- daemon が `/mcp` で MCP（Streamable HTTP、JSON 応答）を直接話すようにした。管理下セッションには URL とトークン（`Authorization: Bearer`）を ACP の `session/new` で渡す。使えるツールは場所がトークンから決める。ハーネスの ACP アダプタが HTTP の MCP に対応していない（`mcpCapabilities.http` がない）と起動を失敗させる。
- 外部セッションは、ブローカーの鍵で `/mcp` に `initialize` すると登録され、トークンが `Mcp-Session-Id` で返る。MCP のセッションを閉じる（DELETE）と終わる。
- `agora call` も `/mcp` の `tools/call` を使う。`/api/register`、`/api/tools`、`X-Agora-Unread`、`agora mcp`、`bridge.py`、Channels での押し込み、外部セッション側でのツールの絞り込み（`AGORA_TOOLS`）はなくなった。
- agora-pi は Node の fetch ではなく `node:http` で接続する。Node の fetch は応答ヘッダーを 300 秒しか待たず、`receive` の最長 600 秒に足りないため。

## v0.11.0（2026-11-20）：pi は SDK で動かす、要件は LiteLLM で判定する

- ユーザーの指摘：「会話と記録などは、ハーネスに聞くのではなく、litellmから作った方がより信頼性高いのでは？」「隔離を何のためにやっていたか考えて欲しい」。隔離の目的は、モデルの文脈をハーネスとモジュールと依頼だけにすること。要件書を、手段（どのファイルを読まないか）ではなく、モデルに何が渡るかで書き直し、判定は LiteLLM の記録で行うことにした。
- ユーザーの考え：「sdkならコンテキストが他から入る余地がない（そのための隔離）ためより扱いやすく思えた」。pi-acp をやめ、pi の SDK で自作したアダプタ `agora-pi`（`images/pi/agora-pi.mjs`）にした。pi の設定・skill・指示ファイル・拡張は探さず、agora が渡したものだけで会話を作る。MCP は pi 同梱の `@earendil-works/pi-mcp` でつなぎ、pi のツールとして直接渡す。仮想キーはアダプタのプロセスだけが持つ（pi-acp 版では bash から読めた）。
- pi-acp のために入れた変更（設定ファイルの生成、起動前に MCP の一覧を確定させる順序）は戻した。
- LiteLLM に本文を残すようにした（`store_prompts_in_spend_logs: true`、DB の切り詰めを外す `MAX_STRING_LENGTH_PROMPT_IN_DB`）。設定は場所（`agora-run`）側。
- 実 API で確認：romaji 1 件は 2 回・入力 4,876 トークン・$0.00034、caller は 4 回・14,641・$0.00097、romaji 6 件は 11 回・27,071・$0.0027。最初のリクエストの中身は要件どおりだった。見えるツールは、caller ではモジュールで許した 5 つだけ、romaji では send だけ。指示ファイルはモジュールのもの 1 つだけ。
- pi は Anthropic へのリクエストに、見えないプレースホルダーのツール（`__pi_deferred_placeholder__`、`defer_loading: true`）を足す。キャッシュを崩さないためのもので、モデルからは見えない。
- 未対応：pi での会話の再開（clone）。要件の判定の自動化。

## v0.10.0（2026-11-19）：pi のアダプタ

- ハーネスに pi を足した（pi-acp 経由。`images/pi/Dockerfile`）。モジュールから何を写すかを `docs/harness-adapters.md` に文書として定めた。
- ユーザーの要望：「少なくともtoolやskillと同様にmcpも初手で呼べるツールの一覧が表示されるようにしてほしい」。pi の MCP は既定で codemode（ツールを宣言しない）なので、すべて `direct` にした。
- ユーザーの方針：「pi独自の機能に頼らない」。codemode・拡張・パッケージは使わず、`cacheWarming` は切った。
- pi-acp は ACP の mcpServers を pi に渡さないので、アダプタが pi の `mcp.json` を書く。コンテナには設定を起動時に一度だけ送るので、MCP サーバーの一覧はプロセスの起動前に確定させるよう順序を変えた（`Runner.bridge_command` を追加）。
- 作業場所から除去するものに `.pi` と `.agents` を足した。
- `docs/harness-adapters.md` は、特定のハーネスに依存しない、どのアダプタにも求める要件として書き直した。ユーザーの言葉：「今あるハーネスのどこに移すのかを列挙してほしいんじゃなくて、特定のハーネスに依存しない、どんなハーネスに対しても満たしてほしい要件についてまとめてほしい」。
- pi-acp の版は `images/pi/Dockerfile` に固定。壊れたら pi の RPC モード（または SDK）に直接つなぐ自前のアダプタに切り替える。
- 実 API（Haiku 5.5、LiteLLM 経由、同じモジュールで runtimes だけ替えた）での比較：

  | 実行 | Claude Code | pi |
  |---|---|---|
  | romaji 1 件 | 3 回 / 74,437 トークン / $0.0056 | 2 回 / 4,731 / $0.00052 |
  | caller（caller 分） | 5 / 156,974 / $0.0070 | 4 / 14,687 / $0.00098 |
  | caller（子の romaji 分） | 3 / 74,879 / $0.0021 | 2 / 4,762 / $0.00028 |
  | romaji 6 件 | 17 / 411,555 / $0.016 | 11 / 26,758 / $0.0024 |

  pi でもモデルの確認、send での返信、caller の手順は守られた。LiteLLM 経由でもキャッシュは効いた。質は 6 件で差がまちまち（pi は英語の一文を落とし、Claude Code は ikimast を「いきmast」にした）。質の比較は評価ケースを繰り返し流してから。未確認：pi での clone、builtinTools: true。

## v0.9.0（2026-11-17）：LiteLLM と OpenTelemetry

ユーザーとの合意（要件図：https://claude.ai/artifact/1u1fvwYxCRiHAgPCoygNRB）：

- **調査の結論**：認証の保管・MCP の接続・閲覧 UI は外注できる。LiteLLM Proxy は「まさにそれが欲しかった」、OpenTelemetry を使う、Open WebUI は不採用、op run は今は不要（ユーザー）。
- **規約**：Claude Code の公式文書（Legal and compliance）では、サブスクの OAuth は Claude Code など純正アプリの通常利用のためのもので、Agent SDK を使うものを含む開発者のものは API キーを使う。開発者は Claude.ai の認証情報やトークンを保存・仲介してはならない。agora が OAuth トークンを保存してアダプタに渡すのはこれに当たりうるので、API キー（従量課金）に切り替えた。前回クラウドで作った OAuth トークンは使わない。
- **LLM ゲートウェイ**：`agora.yaml` の `llm_gateway`（`url`・`session_url`・`master_key_env`）。セッションごとに LiteLLM の仮想キーを発行（metadata：セッション・モジュール・版・fingerprint・場所）し、`ANTHROPIC_BASE_URL`／`ANTHROPIC_API_KEY` でセッションに渡し、終了時に削除する（Q4「セッション毎の方がいい」）。いまは Claude Code のハーネスだけ。
- **トレース**：`agora.yaml` の `telemetry.otlp_endpoint`。`invoke_agent <モジュール>`（子セッションは親の下）→ `turn` → `execute_tool`、send はイベント。閲覧は Phoenix（ユーザー：どちらでもいいので Phoenix）。
- **入れなかったもの**：費用の上限（maxBudgetUsd）。ユーザー：「余計なのでいれない。今後もサイレントに余計な機能を入れたりしたら刺す。私は最小でシンプルなものを作りたい。何か機能を付け足すのは、実際に困ったときや、必要なのが明らかすぎるときで十分」。**機能を足す前に必ず聞くこと。**
- **モデル**：無料モデルは無料枠に制限があるので使わない（ユーザー）。romaji・akinator・caller は Haiku、コアは Sonnet。モジュールに認証は書かない。
- テスト 90 件（偽の LiteLLM と、メモリ上のスパンの受け取りで確認）。

## v0.8.0（2026-11-15）：プロファイルを廃止し、起動条件をモジュールの plugin.json に

ユーザーの方針と合意（要件図：https://claude.ai/artifact/13CcgZ1w9dByA7ZkvPsxUm）：

- 「プロファイルは、モジュールに含める。plugin.json に書けばいい。agora は対象のセッションの起動条件については完全にモジュールを参考にする」「プロファイルという言葉は紛らわしいので、モジュールとその設定、つまり plugin.json で統一」。コード・文書から「プロファイル」を消した（`profiles.py` → `spec.py`、`list_profiles` → `list_modules`、`spawn` の `profile` → `module`、`agora profiles` → `agora modules`、DB の列 `module_id`）。
- **起動条件**は `plugin.json` の `extensions["io.github.hoho-hoi.agora"]`：`runtimes`（`harness`・`version`・`model`・`env`・`login`）、`tools`、`builtinTools`、`sessionMode`、`limits`、`spawnableBy`、`instructions`。
- **イメージ**（Q1）：モジュールはハーネスと版だけを書き、agora が `images/<harness>/Dockerfile` から `agora/<harness>:<版>` を作る（初回のみ）。使ったイメージの ID を `session.process` に記録。「agora 側にモジュール固有の文脈は入れない」（ユーザー）。
- **起動条件の候補**（Q2）：`runtimes` を並べられ、この場所で使えるもの（参照する環境変数がそろっている）を上から選んで記録する。ただし「再現性が重要なので、運用ではモデルをあまり変えたくない」（ユーザー）ので、ふだんは1つにする。
- **認証**（Q3）：モジュールの `env` に `"CLAUDE_CODE_OAUTH_TOKEN": "${AGORA_CLAUDE_OAUTH_TOKEN}"` のように、マシンの環境変数への参照だけを書く。値はモジュールにも argv にも履歴にも残らない。OAuth でもこの形が正解かはユーザーも自信がないとのこと（要観察）。
- **権限**：「権限はフルでいい。人間に承認をもらうのではなく自動で動いてほしい。やってほしくないことは、そもそもツールや MCP から外す」（ユーザー）。`permissions` を廃止し、常に許可。ハーネス組み込みのツールは `builtinTools: false` で一括して止められる（Q4 は未回答のため、方針に合う一括切り替えにした）。
- **場所の設定**（agora.yaml）に残したのは、その場所の事情だけ：`modules`（登録するモジュールと版）、`network`（プロキシ）、`harnesses`（既存イメージや ACP コマンドの差し替え）、`docker.build_args`・`build_network`。作業するリポジトリは `spawn` の `workspace` 引数。
- Gemini と custom のハーネスはなくした（使われていなかった）。テスト 88 件が通る。
- **実機（v0.8）**：クラウド環境で、`agora.yaml` に5つのモジュールをコミットで登録。agora が `agora/opencode:2.3.0` を自動でビルドし、romaji-converter（DeepSeek V4.1 Flash Free）が変換を `send` で返した。caller が `list_modules` → `spawn`（romaji-converter）→ `receive` → `send` → `terminate` と動き、操作者に結果が届いた。module-authoring と improvement-designer は「`AGORA_CLAUDE_OAUTH_TOKEN` がこの場所にない」と明示して起動を断った（期待どおり）。

## 実モデルでの確認（2026-11-15、v0.7.1 + module_ref）

OpenCode Zen の無料モデル（API キー不要）で、クラウド環境の Docker ランナーを使って確かめた。

- **単体**：romaji-converter（`opencode/big-pickle`、`deepseek-v4.1-flash-free`、`glm-5.3-flash-free`）に依頼し、変換結果が `send` で返ってきた（6〜37秒）。要件どおり typo（ikimast）は直さず、shin'you は「信用」になった。
- **セッションからセッション**：caller（OpenCode、big-pickle）に依頼すると、`list_profiles` → `spawn`（romaji-opencode、依頼の本文をそのまま task に）→ `receive` → `send` → `terminate` の順に動き、操作者に変換結果が届いた。子のセッションの親は caller と記録された。
- 本物のモデルが「最後の文章ではなく `send` で返す」ことと、`permissions: deny` でも OpenCode では agora のツールが使えることを確認した。
- 無料モデルの条件（OpenCode Console の文書）：期間限定。Big Pickle・Iceman・Inkling 2 Small・Flint 40B・MiMo・Nemotron は収集データを改善や学習に使う。GLM-5.3-Flash・DeepSeek V4.1 Flash・MiniMax M3.1 Flash・LongCat 2.5（1日100リクエスト、中国でホスト）は提供元がゼロリテンション。無料モデルは OpenCode からのみ使える。
- **クラウド環境の注意**：このクラウドのコンテナは、セッションのプロキシ（127.0.0.1 の HTTPS CONNECT プロキシ）に直接届かない。Docker ネットワークのゲートウェイ（172.18.0.1:3128）からそのプロキシへの TCP 中継を動かし、プロファイルの `network.proxy` に指定した。イメージはプロキシの CA を信頼するベース（環境専用、リポジトリ外）から作った。環境の許可ホストに `deb.debian.org` と `opencode.ai` を追加した。
- Claude（Haiku 5.5）での確認は、Anthropic の認証をこのクラウド環境に置けないため未実施。

## v0.7.1（2026-11-15）：OpenCode のアダプタ、モデルの確認、実機での起動

- **実機**：クラウド環境で `dockerd` を起動し、`images/claude-code`（claude-agent-acp 0.75.1）と `images/opencode`（@opencode/cli 2.3.0）をビルドした。どちらも agora から起動して ACP の `session/new` まで通った（モデルの呼び出しは認証待ち）。この環境のプロキシは https の CONNECT しか通さないので、ビルドには apt を https にした環境専用のベースイメージを使った（リポジトリには入れていない）。
- **OpenCode のアダプタ**：`runtime.harness: opencode`。ユーザーの方針「モジュールは特定のハーネスに依存させず、OpenCode 依存のロジックは agora のアダプタに置く」による。設定はプロファイルとモジュールから作り、ホストとプロジェクトの設定は読まない（README「OpenCode で動かす」）。
- **モデルの確認**：OpenCode は provider の認証がないと無料の別モデルで黙って始めた。再現性のため、ACP がモデルの選択肢を示すときは、起動時に確かめて切り替え、選べなければ失敗させる。Claude Code のアダプタはプロファイルのモデルを現在値として返すことを確かめた。
- **list_profiles がモジュールを取得する**：リポジトリに固定したモジュールが初回起動まで「not fetched yet」と表示され、説明で選べなかったため。
- 見本のモジュール `examples/modules/caller` と、romaji-converter・akinator の移行（各リポジトリの `task/agora` ブランチ）。
- テスト 89 件が通る。

## v0.7.0（2026-11-14）：名前を agora に、モジュールを Agent Plugins に

ユーザーとの合意（要件図：https://claude.ai/artifact/59vGrW6ZaeMtUU7M8KF58o）：

- **名前**：harness-broker（コマンド `hb`）を **agora** に変えた。ディレクトリ `agora/`、パッケージ `agora`、コマンド `agora`、設定 `agora.yaml`、ブリッジの MCP サーバー名 `agora`（許可は `mcp__agora__<ツール>`）、環境変数 `AGORA_*`、ヘッダー `X-Agora-*`、ネットワーク `agora-net`、イメージ `agora/<harness>`。PyPI の `agora` と `agora-agents` は無関係の他人のパッケージ（SLURM のジョブ管理と Agora.io の SDK）なので、公開するときは配布名を変える必要がある。
- **requirements / evaluations は agora の要件ではない**：利用者の開発の流儀として扱い、agora はどの構成も前提にしない。`module.path` の既定値を `execution` からリポジトリのルート（`.`）にし、README・テスト・例からこの名前を消した。
- **モジュール＝Agent Plugins 1.0.0 のパッケージ**（Dockerfile にあたるもの）：目印はルートの `plugin.json`（閉じたスキーマ）、skill は `skills/` の直下、MCP サーバーは `mcp.json`。規格が扱わない指示は、規格どおり拡張名前空間 `io.github.hoho-hoi.agora`（`plugin.json` の `extensions` と同名のディレクトリ）に置く。名前空間の名前は仮で、あとで変えてよい（ユーザー）。
- **module.json は廃止**：見つかると移行を促すエラー。akinator・romaji-converter のモジュールはまだ module.json なので、プロファイルの例に注記を入れた。両リポジトリの移行と ref の更新が必要。
- **mcp.json**：モジュール全体をセッションの `<agora dir>/module` に写し、`${PLUGIN_ROOT}` と `./` で始まる command をそこに置き換えて、ACP `session/new` の mcpServers でブリッジと一緒に渡す。stdio と http（streamable-http）。command は単一の実行ファイル、cwd は不可（ACP にない）、リモートは https のみ、`agora` は予約名、プロファイルの mcpServers と名前が重なるとエラー。
- **サブエージェントは持たない**：別のエージェントが要るなら agora で別セッションを起こして話す（ユーザー）。
- skill のディレクトリ名と SKILL.md の name の一致を検査する。キャッシュの完了印はチェックアウトの外（`<ref>.complete`）に置く（ルートをモジュールにしたとき印がモジュールに混ざらないように）。
- 確かめたこと：`test_units`・`test_e2e`・`test_places` の 86 件。`test_docker` は Docker デーモンのない環境だったので未実行。

以下の古い節は旧名（harness-broker、`hb`）のまま残している。

## v0.6.1（2026-10-23）：idempotency_key を廃止

ユーザーの指摘：同じものを2回送ってしまう害は小さく、送信失敗をどうにかするのはエージェントの責務ではない。届いたかどうかは send の結果で分かる。

- `send` から `idempotency_key` を外した（渡すと 400）。索引の列と一意索引も新しい索引からはなくした（古い索引に残った列は使わない）。
- 結果が分からなくなるのは「別の場所が受け取ったが返答が途切れた」場合だけなので、場所が同じメッセージ（同じ id）を最大3回まで送り直す（間隔 0.5 秒・2 秒、5xx と接続失敗のときだけ。`message.retry` に記録）。受け手の場所は同じ message_id を1回しか受け取らない。届かなければ 502 で「届いていないかもしれない」と返す。

## v0.6 で変えたこと（2026-10-21）：人と場所

ユーザーの考え：ハブを1つ作るより、セッションごとにサーバーを立てて通信するほうが合理的（大元をどこに置くかの問題がなく、別マシンでの起動も自然にできる）。セッションを人間と捉えたい。人間を全員操り人形にはできない。現実と違うのは、必要な人をその都度作れ、不要ならすぐ消せ、同じ人からいくらでもクローンを作れ、それぞれが考えていることに自由にアクセスできること。「セッション単位は言い過ぎかもしれない」とのことで、サーバーはマシンごと（場所）にし、人ごとに鍵・住所・受信箱を持たせる形を提案して了承を得た。考えを読めるのは、ユーザーに加えて全セッション。

- **場所**（`federation.py`、`identity.py`）：マシンごとの `hb daemon`。名前（`place`）、Ed25519 の鍵（`<state_dir>/place.key`）、信頼する場所の一覧（`peers`：名前・URL・公開鍵）を持つ。場所どうしの要求は `X-HB-Place`・`X-HB-Time`・`X-HB-Signature`（メソッド・パス・時刻・本文の SHA-256 への署名）で認証し、時刻のずれは 300 秒まで。エンドポイントは `/federation/deliver`（メッセージ）、`/federation/quiet`（相手が黙るまで待つ）、`/federation/call`（ツールの代理呼び出し）。第三の場所への中継はしない。`hb place` で他の場所に貼る peers の項目を表示する。
- **人**：どのセッションも鍵を持ち、id は `s-` + SHA-256(公開鍵) の先頭16桁（自己証明）。住所は `id@場所`。秘密鍵は場所が持ち、コンテナには渡さない。操作者の id は `operator` のままで、場所の鍵で署名する。
- **署名付きメッセージ**：送信者の鍵で id・from・to・thread_id・reply_to・body・sent_at に署名する。受け取る場所は、from の場所が届けた場所と同じか、公開鍵が id と合うか、署名が正しいかを確かめる（操作者なら peers の場所の鍵で確かめる）。`messages` 表に `from_name` と `sig` の列を足した（古い索引には自動で足す）。from_id は住所、to_id は住人の id（自分の住人が外に送った写しは相手の住所）。
- **別の場所へのツール**：`spawn` と `list_profiles`・`list_sessions` に `place`、`status`・`terminate`・`clone`・`history` は `id@場所` で別の場所に回す。別の場所での spawn は task なしで起動し、task は呼び出した人からの署名付きメッセージとして送る。親は住所で記録し、`spawnableBy` の役割（operator・external・プロファイル id）と深さも場所をまたいで引き継ぐ。別の場所の操作者はこちらでも操作者。
- **receive(from=別の場所の人)**：郵便は自分の受信箱に届く。黙ったかどうかは、待っている間、相手の場所に `/federation/quiet` で長めに問い合わせる。名前で指定したら相手の場所の `status` で id にする。
- **clone**：元の人のワークスペースをその時点で写し（`Runner.snapshot_workspace`）、ハーネスの記録を回収して（`auth.json` は除く）、新しいコンテナで ACP `session/load` によって会話を再開する。指示・設定・skill はプロファイルから作り直し、記録だけ上書きしないよう重ねる。`loadSession` のないハーネスでは失敗させる。per_message のプロファイルはワークスペースだけ写す。起動の可否は spawn と同じ規則。
- **開かれた履歴**：閲覧制限をなくし、`history` に `wait`（最大 600 秒、新しい記録が出たら返る）を足した。別の場所の人の履歴はその場所から取る。
- ブリッジ 0.6.0：`clone` ツール、`place` 引数、`history` の `wait`、指示に住所とクローンと開かれた履歴を書いた。名前に `@` は使えない（`-` に置き換える）。
- 偽エージェント：`session/load`（記録から記憶を戻す）、`REMEMBER`・`MEMORY`・`WRITE`・`READ`。ほかのエージェントの `echo:` には返さない（偽エージェントどうしが永遠に言い返さないように）。
- テスト：`test_places.py`（同じプロセスで pc1 と pc2 を動かす。場所をまたぐ会話・黙った検知・ツール・spawn の規則・偽造や未知の場所や古い要求の拒否・中継の拒否・クローン・開かれた履歴と追従）。`test_units` 40 件、`test_e2e` 27 件、`test_places` 13 件、`test_docker` 3 件（コンテナでのクローンを追加）が通る。Docker Hub に届かないので、テスト用イメージは v5 の上に新しいファイルを重ねて作った。
- 未確認：別々のマシンでの通信。本物のハーネスでの `session/load`（ローカルランナーでは作業ディレクトリの絶対パスが変わるので、Claude Code は記録を見つけられないかもしれない）。

## v0.2 で追加したこと（2026-10-17）

- **モジュール**：`module.json` を持つ、ハーネスに依存しない定義を、プロファイルの `module`（`repo` + `ref` + `path`、または開発用の `local`）で参照できるようにした。コミットごとに `<state_dir>/modules/` へ一度だけ取得する。取得元とファイルのハッシュを `session.module` イベントに記録する。
- **runtime の新しい項目**：`messageFormat`（`envelope` / `body`）、`sessionMode`（`persistent` / `per_message`）、`brokerTools`、`permissions.deniedTools`。
- **`send` の `wait`**：v0.3 で廃止（`receive` に置き換え）。
- **既存の試験用モジュールを移行**：akinator（branch `task/harness-broker`）と romaji-converter（同）。プロファイルの例は `profiles/examples/akinator*.yaml`、`romaji-converter.yaml`。偽の ACP エージェントで、ローカル参照とコミット固定の両方の通しの確認を済ませた。
- 履歴のビューワーは、ユーザーから既存のビューワーを受け取ってから対応する。

## v0.5 で変えたこと（2026-10-19）：Codex を ChatGPT プランで動かす

ユーザーの依頼：GPT のサブスクリプションで実際に検証したい。Plus・Pro ではアクセストークン（`CODEX_ACCESS_TOKEN`、`at-…`）は作れない（Business・Enterprise のみ）ため、ChatGPT ログイン（`auth.json`）を使う。

- **調べたこと**（Codex のソース 8c07694、codex-acp 2.2.2 のソース）：リフレッシュトークンは1回限り（再使用すると `refresh_token_reused`）。Codex が更新するのは、アクセストークンの期限まで5分を切ったとき（JWT の `exp`）。アクセストークンはおよそ10日有効。注釈のない MCP ツールは既定（Auto）で承認が要る。codex-acp は `NO_BROWSER` でブラウザログインを隠し、`INITIAL_AGENT_MODE` で承認と sandbox の組を選ぶ（既定の `agent` は Codex 自身の自動レビュー）。ウェブ検索の既定は `cached`（有効）。
- **作ったもの**：`logins.py`（ブローカーのログインを読み、リフレッシュトークンを空にした写しを作る。期限が `maxRuntimeMinutes` + 30分より短ければ起動しない）、`runtime.login: chatgpt`、設定 `codex_login_dir`、`hb codex-login [--status] [--device-auth]`、Codex の `config.toml` に `cli_auth_credentials_store = "file"` と（deny なら）`web_search = "disabled"`、環境変数 `NO_BROWSER=1` と `INITIAL_AGENT_MODE`（deny → read-only、それ以外 → workspace-write）。収集した記録から `auth.json` を消す。トークンは履歴で伏せる。ブリッジのツールに MCP 注釈を付けた（send・receive・spawn は破壊的でない・外に出ない、terminate は破壊的、問い合わせは読み取りのみ）。
- `images/codex/Dockerfile` の codex-acp を 2.2.2 にした（以前の 1.10.0 は誤り）。Codex 用のプロファイル例は `profiles/examples/codex/`（id は Claude 版と同じなので、どちらかを `profiles_dir` に置く）。
- 未確認：実機での一連の動作（ここからは npm と Docker Hub に届かず、イメージを作れない）。model 名（例は `gpt-5.5`。プランで選べるものに合わせる）。ログインの自動更新は未実装（curie の例のように、ブローカーが `codex app-server` の `account/read {refreshToken: true}` で更新する案がある）。
- テスト：`test_units` と `test_e2e` で 60 件、`test_docker` 2 件が通る。

## v0.4 で変えたこと（2026-10-19）：最後の文章に意味を持たせない

ユーザーの指摘：返事を求めないメッセージもあるので、最終応答を特別扱いすべきではない。akinator や romaji も本来 send で送り合う想定で、`ecosystem_send` のような接頭辞も要らない。元の仕様書は捨てて一から書き直す。

- **自動のメッセージを全廃**：v0.3 の「最後の文章を返信にする規則」、空のときと終了時の通知メッセージ、`origin` をなくした。ブローカーは自分からメッセージを作らない。最後の文章は `turn.end` に記録するだけ。終了時に残った未読は捨てて `message.dropped` に残す。
- **相手が黙ったことは receive で分かる**：`receive(from=X)` は、X が終了したか、管理下セッションの X が待機中で未読もないとき、待たずに空で返る（`from_quiet`、`from_state`）。X が待機・終了に移るとき、X を待っている receive を起こす（`Session.watching`）。
- **返信は宛先を省ける**：`send(reply_to=m)` は m の送信元に届く。m が自分宛てでなければ 400。
- **`brokerTools` を一覧に**：`[send]` などで渡すツールを選ぶ。ブリッジは `HB_TOOLS` で一覧を絞り、デーモンもトークンごとに 403 で拒否する。Claude Code の `settings.json` には `mcp__hb__<ツール>` を許可として書き込む（`permissions.mode: deny` でも send が使えるように）。
- **見出しだけの形式に**：`messageFormat` を廃止。管理下セッションには `from:`、`message_id:`、`thread_id:`（返信なら `in_reply_to:`）の見出しと本文を渡す。接頭辞（`[harness-broker]`）も末尾の注記もなくした。
- テストの偽エージェントは、実際のエージェントと同じく、ブリッジを常駐させて `send(reply_to=…)` で返す。
- akinator と romaji-converter のモジュールを「受け取ったメッセージへの返信として send で送る」に戻し（前回、最後の文章で答える形にしたのは読み違い）、プロファイルを新しいコミット（akinator e776597、romaji 802842a）に固定した。指示に send があるときだけ send で返す偽エージェントで、両方の通しを確認した。古い指示のコミットでは、akinator が 0.3 秒で「返信せずにターンを終えた」と止まることも確かめた。

## v0.3 で変えたこと（2026-10-19）：通信を send と receive だけにした（v0.4 で一部を撤回）

ユーザーとの議論で「最終応答は本質的な概念ではない。機能は少なく本質的なものに揃える」と決め、仕様書に「通信モデル」の章を足してから作り直した。

- **受信箱を1つに**：管理下・外部・操作者のどのセッションも、メッセージ表（`messages`）が受信箱。未読は `receive` で取り出すか、管理下セッションならターンの終わりにブローカーが最も古い未読を次のプロンプトにする（ターンを終える＝無期限の receive）。キューは廃止。
- **`receive(from?, reply_to?, wait?)`**：`inbox` を置き換え。管理下セッションもターン中に呼べる。1回の待ちは最大 600 秒。
- **廃止**：`inbox`、`send` の `wait` と `auto_reply`、ブリッジの piggyback（`HB_PIGGYBACK`）。
- **通知**：`receive` 以外のツールの HTTP 応答に `X-HB-Unread`（件数と送信元）を付け、ブリッジが結果の後ろに1行足す。本文は渡さず既読にもしない。
- **最終応答の翻訳規則**（`sessions/launch.py` の `_turn_boundary`（当時は `sessions.py`））：返信していなければ最後の文章を返信として送る、返信していれば履歴だけ、空なら通知。**返信で始まったターンは何も自動で送らない**（自動の返信が往復し続けるのを防ぐ。仕様書の規則に足した条件）。
- **最後の文章**：ACP の `tool_call` 更新で区切り、最後の空でない区間を使う（ツール呼び出し前の「確認します」などは返信にしない）。
- **`origin`**：メッセージに `send` / `final` / `notice` を記録し、`receive` の結果にも出す。v0.2 の索引には列を自動で足す。
- **`spawn` の結果に `task_message_id`**：最初のタスクへの返事を `receive(reply_to=…)` で待てる。
- **終了時**：未読を破棄し（`message.deliver` の via=`dropped`）、返事を待っている送信元に通知する。外部セッションの終了でも同じ。
- akinator の `run_case.py` と romaji-converter の `run_examples.py` を send → receive(reply_to) に移した。偽の ACP エージェント（役を演じるもの）で、実際のブローカーを通して akinator の正解・上限の2ケースと romaji の例を通した。
- テスト：`test_units` 27 件、`test_e2e` 25 件、`test_docker` 1 件がすべて通る。

## 次にやること（優先順）

0. **モジュールの移行**（v0.7）：akinator と romaji-converter のモジュールを plugin.json ＋ `io.github.hoho-hoi.agora/AGENTS.md` に移し、`profiles/examples/` の ref を新しいコミットにする（下の手順の `hb` は `agora` に読み替える）。
1. **実機での確認**（v0.6 の場所とクローンも）：`images/claude-code/Dockerfile` をビルドし、`profiles/examples/romaji-converter.yaml` の image を書き換えて、romaji-converter の `evaluations/run_examples.py` を通す（安い）。次に akinator の `evaluations/run_case.py` を上限を小さくして通す。キーは `ANTHROPIC_API_KEY`（だめなら `CLAUDE_CODE_OAUTH_TOKEN`）。あわせて `claude-agent-acp` の版と挙動、`deniedTools` が効くかを確認する。
2. **外部の Claude Code**：`hb mcp --channel` で、Channels 経由で受信できるか確認する。
3. **2台のマシン**：README の「場所をつなぐ」の手順で、手元の PC と別のマシン（または VM）を peers にし、別の場所での spawn と会話、`receive(from=…@場所)` の黙った検知、別の場所の履歴の追従を確かめる。クローンは、本物の claude-agent-acp と codex-acp で `session/load` が通るかを見る。
4. **Codex（ChatGPT プラン）**：README の「Codex を ChatGPT プランで動かす」の手順で、romaji-converter → akinator の順に実機で通す。最初に見るのは、codex-acp が起動して `session/new` が通るか、モデルが send で返すか、send に承認が求められないか。
5. **リポジトリへの組み込み**：このリポジトリの `Makefile` と CI に harness-broker のテストを入れる。CONTRIBUTING により `make test` が必須。
6. **通信モデルの残り**（仕様書の未決事項）：作業を止めるメッセージの表し方、ハーネスのフックでの通知（すべてのツール呼び出しの切れ目）、通知に載せる内容。実機では、モデルが send で返すか（最後の文章で答えて終わらないか）と、`mcp__hb__send` の許可だけで claude-agent-acp が確認なしに send を使えるかを最初に見る。
7. **残りの未実装**：MCP Tasks、外向き通信の制限（egress プロキシ）、Gemini への組み込み、起動後の設定検証（README の「未実装・未確認」も参照）。

このリポジトリの開発ルールは `.cursor/rules/*.mdc` と CONTRIBUTING.md にある（役割分担と TDD）。
