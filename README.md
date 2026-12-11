# bb-writ

bb-writ（読み方：ビービー・リット）は、Claude Code・Codex・Grok Build・Antigravity CLI 向けのスキルのプラグイン。入口のスキルが「直して」「作って」「調べて」といった普通の依頼を受け、リポジトリを読んで実装・修正・調査までやり遂げ、実物で動作を確かめた結果を根拠とともに返す。Issue の書式に整えたり、対象のリポジトリを登録したりする準備は要らない。

紹介動画（35 秒）。中盤は、実際の Claude Code のセッションで和暦の不具合を直す様子を早送りしたもの。

https://github.com/user-attachments/assets/dd9c669e-0d1e-4645-a631-ea70809b345a

## 前提

基本機能に要るもの。基本機能は、手元で調べる・直す・確かめて、手元のブランチに入れるまでの使い方。push・PR まで頼む場合と、`delegate`・`interrogate`・`reflect`・`playbook-eval` を使う場合は、[任意機能の準備](#任意機能の準備)も要る。

- OS：Linux・macOS・WSL2。Windows のネイティブ環境（PowerShell など）は対象外。入口がファイルに書く前に実行する `scripts/work.py` が、Unix にしか無い `fcntl` を使うので動かない。読むだけの使い方も、ネイティブ環境では確かめていない。Windows では、WSL2 の中に CLI を入れて、その中で起動する。
- CLI：Claude Code・Codex・Grok Build・Antigravity CLI（`agy`）のどれか 1 つ。Antigravity CLI では、bb-writ は書く子を立てず、判定を任せる子だけを起動する（[任意機能の準備](#任意機能の準備)）。
- Python：3.9 以上を `python3` で起動できること。標準ライブラリだけを使うので、パッケージは要らない。macOS では、Command Line Tools に付く `python3`（3.9）で足りる。
- git：2.38 以上（`git --version`）。タスクの作業場所の一覧に 2.36、squash・rebase で統合した後の片付けの確認に 2.38 で入った機能を使う。macOS では、Command Line Tools に付く `git` がこれ以上なら足りる（macOS 15 の Command Line Tools は 2.39.5 と報告されているが、手元では確かめていない）。
- GitHub CLI（`gh`、ログイン済み）：Issue・PR を名指しして頼むときと、push・PR などの外部操作の前にアカウントと書き込み権限を確かめるときに使う。gh が無いと、名指しした Issue・PR の本文とコメントを読めず、GitHub への外部操作はこの確かめで止まる。Issue・PR を名指しせずに、リポジトリを読む・手元で直すだけなら要らない。

bb-writ 専用のログイン（専用ログイン）・dotenvx・もう 1 つの CLI は、push・PR まで頼むときと任意機能で使う（[任意機能の準備](#任意機能の準備)）。専用ログインが無いと、bb-writ は書く子（実装を書く子）と判定を任せる子（成果物の検証・審査・直しの確かめ・返す前の判定をする子）を立てられない（役ごとの説明は[仕組みと含まれるスキル](#仕組みと含まれるスキル)）。手元の作業は入口が自分で書き、子が無いことを返答に書いて進む。タスクの作業場所から手元のブランチへの統合（`work.py integrate`）は、返す前の判定の子を専用ログインが無いせいで起動できなかった記録で通る（入口が統合の前にその子の起動を試み、bb-writ がその記録を残す）。push・PR は拒否される。

## インストール

使う CLI（[Claude Code](https://code.claude.com/docs/en/setup)・[Codex](https://developers.openai.com/codex/cli)・[Grok Build](https://docs.x.ai/build/overview)・[Antigravity CLI](https://antigravity.google/) のどれか）をインストールしてから、その CLI の手順を実行する。

### Claude Code

```sh
claude plugin marketplace add B16B1RD/bb-writ
claude plugin install bb-writ@bb-writ
```

### Codex

```sh
codex plugin marketplace add B16B1RD/bb-writ
codex plugin add bb-writ@bb-writ
```

入れた後に Codex を起動すると、「Hooks need review」の画面が出て、bb-writ の hook の信頼を求められる。「Review hooks」で開くと、Source が `Plugin - bb-writ@bb-writ` で、Command が `scripts/push_guard.py`（守りの hook）を動かす。

Codex は信頼した hook を動かす。ただし、入口を呼んだかを Claude Code の会話記録の形で見るので、Codex のセッションでは何も止めない（下の「仕組みと含まれるスキル」）。そのため「Trust all and continue」と「Continue without trusting」のどちらを選んでも、bb-writ の動きは変わらない。

### Grok Build

```sh
grok plugin install B16B1RD/bb-writ --trust
```

`--trust` は、プラグインを信頼して有効にすることの確認で、付けないと Grok Build は導入せずに止まる。bb-writ が有効にするのはスキルと、Claude Code 向けの hook 2 つで、MCP サーバーは含まない。Grok Build は hook を 2 つとも読み込んで動かすが、Grok Build のセッションでは何も止めず、案内も足さない（下の「仕組みと含まれるスキル」）。

Grok Build は Claude Code のプラグインも読む（Claude 互換の既定の設定）。Claude Code に bb-writ を入れてあれば、Grok Build に入れなくても使える。両方に入れた場合は、Grok Build に入れたほうが使われる。

### Antigravity CLI

```sh
agy plugin install https://github.com/B16B1RD/bb-writ
```

Antigravity CLI が読み込むのはスキルだけで、hook は読み込まない（Claude Code 向けの hook は働かない。下の「仕組みと含まれるスキル」）。`agy plugin install` で入れた bb-writ が、空の設定の置き場の `agy plugin list` に出ることと、手元の Antigravity CLI のセッションで入口が `conduct` と手引きの SKILL.md を全文読んで進んだことを確かめた（WSL2 の Ubuntu 24.04、Antigravity CLI 1.5.25、2026-12-07）。

上の 5 つのコマンドで bb-writ が入り、各 CLI のプラグインの一覧に出ることを確かめた（WSL2 の Ubuntu 24.04、Claude Code 2.1.332・Codex 0.172.0・Grok Build 1.0.94、2026-11-26）。確かめでは、CLI ごとに空の設定の置き場を使った。Claude Code の `marketplace add` は、GitHub の SSH の鍵を使えるときは SSH で、使えないときは HTTPS で取得した。macOS と、WSL2 でない Linux では確かめていない。

インストール後は、新しい CLI セッションを開いて使う。

## 使い始める

依頼文の書き方（どこまで任せるか、Issue からドラフト PR・マージまでの進め方、`unknowns` との使い分け）は[はじめての bb-writ](docs/getting-started.md) にある。

その次に読むのは[スキルの使い方](docs/skills.md)。`interrogate`・`reflect`・`correct` など、自分で呼ぶスキルの頼み方と返ってくるものを 1 本ずつ説明している。

作業するリポジトリで CLI を開き、入口のスキルを明示して頼む。たとえば README を調べるだけなら、次のように入力する。

Claude Code:

```text
/bb-writ:bb-writ README を読み、このプロジェクトの使い方を説明して。ファイルは変更しないで。
```

Codex:

```text
$bb-writ:bb-writ README を読み、このプロジェクトの使い方を説明して。ファイルは変更しないで。
```

Grok Build・Antigravity CLI:

```text
/bb-writ README を読み、このプロジェクトの使い方を説明して。ファイルは変更しないで。
```

Antigravity CLI は、`--add-dir ~/.local/state/bb-writ` を付けて起動する。bb-writ は、変更を書く作業場所（タスクの worktree）をこの置き場の下に作る。非対話（`agy -p`）で付けずに起動すると、その作業場所への書き込みが拒否され、入口は直しを書けないまま止まった（Antigravity CLI 1.5.25、2026-12-07）。

```sh
agy --add-dir ~/.local/state/bb-writ
```

Claude Code は、普通の依頼文だけでは入口を使わない。入口の名前を付けずに使わせるには、作業するリポジトリの `CLAUDE.md` に「技術的な仕事は、まず bb-writ:bb-writ スキルを使って始める」と書く。Codex と Grok Build は、入口の名前を付けない普通の依頼でも入口を最初に読んだ（テストでの観測）。どの CLI でも hook の設定は要らない。

CLI を非対話で動かすときは（`claude -p` など）、Claude Code では `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` を付ける。付けないと、背景の処理の途中の文（「終わると通知が届きます」など）が結果として出て、`--output-format json` や stream-json の利用者が完成の報告と取り違える。

```sh
CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 claude -p "/bb-writ:bb-writ <依頼>" --output-format json < /dev/null
```

## 並行して開発する

Claude Code を複数起動する場合も、Claude Code と Codex を組み合わせる場合も、それぞれに別のタスクを依頼できる。Git に書くタスクは bb-writ が専用の worktree・ブランチを作り、同じ checkout を同時に編集しない。読むだけの調査には作らない。

ローカルに統合するときは、最新の統合先を取り込んで検証し、反映を直列にする。検証後に統合先が進んだら、最新の組み合わせで検証し直す。途中のタスクは作業場所と記録を残して再開できる。PR が必須の対象では、そのリポジトリの統合方法に従う。

手動で作業場所を調べるなら `python3 <プラグインの置き場>/scripts/work.py task list --dir <元の checkout>`。準備・再開・統合・片付けの詳細は [`playbook-parallel`](skills/playbook-parallel/SKILL.md)。worktree で必要な依存の準備と、DB・ポートなどの分離には対象の開発手順を使う。

## 更新

インストールに使った CLI で実行する。marketplace の情報を先に更新し、プラグインを更新する。

バージョンごとに変わったことは [`CHANGELOG.md`](CHANGELOG.md) にある。新しいバージョンが出たときに知らせを受けるには、GitHub のリポジトリで「Watch」→「Custom」→「Releases」を選ぶ。

### Claude Code

```sh
claude plugin marketplace update bb-writ
claude plugin update bb-writ@bb-writ
```

更新後は Claude Code を再起動する。

### Codex

Codex はバージョンごとの写しを置くので、marketplace の更新後に削除・再追加する。

```sh
codex plugin marketplace upgrade bb-writ
codex plugin remove bb-writ@bb-writ
codex plugin add bb-writ@bb-writ
```

更新後は、新しい Codex セッションを開く。

更新した後に Codex を起動すると、インストールの後と同じ「Hooks need review」の画面がまた出る。Codex は hook の信頼を bb-writ の全ファイルの中身に結び付けていて、更新でファイルが変わると信頼を求め直す（Codex CLI 0.177.1 のソースと、手元の設定に残る値で確かめた）。選び方は[インストール](#codex)と同じで、どちらを選んでも bb-writ の動きは変わらない。

### Grok Build

GitHub から入れた場合、`update` は既定のブランチの最新の commit を取り込む（リリースのタグではない）。

```sh
grok plugin update
```

手元のディレクトリから入れた場合は写しが置かれ、`update` は「already live」と表示しても変更を取り込まない。削除して入れ直す（削除はプラグインの名前で指定する）。

```sh
grok plugin uninstall bb-writ
grok plugin install <ディレクトリ> --trust
```

更新後は、新しい Grok Build セッションを開く。

### Antigravity CLI

入れたときと同じ `install` をもう一度実行する。前の写しが置き換わる（手元のディレクトリから入れた場合も同じ）。

```sh
agy plugin install https://github.com/B16B1RD/bb-writ
```

更新後は、新しい Antigravity CLI セッションを開く。

## 仕組みと含まれるスキル

入口のスキル `bb-writ` が呼ばれると、次の順に進む。

1. 進め方の本体 `conduct` を読む。
2. 依頼を言い直す。
3. 最初に手引きを呼ぶ。
4. リポジトリを読む。
5. 必要な原則だけを読んで進める。
6. 「何を実行し、どの結果を見て、依頼を満たすと判断したか」を返す。

Claude Code では、変更を書く依頼の成果物を、入口（指揮者）は自分で書かない。入口は別プロセスの書く子に書かせて、返った実物を確かめる。Codex では、最も難しい種類の依頼だけを書く子に任せ、ほかは入口が自分で書く。Grok Build と Antigravity CLI では、最も難しい種類の依頼も含めて、どの依頼も入口が自分で書く（書く子を立てない）。Antigravity CLI の入口は、判定を任せる子を Claude Code・Codex・Grok Build の専用ログインで立てる。push・PR の前には、新しい文脈の検証役に成果物を検証させる。

この README に出てくる子の役の名前は、次のとおり。

- 書く子：実装（成果物）を書く。
- 検証役：push・PR の前に、成果物をレビュアーの目で読む（スキルの本文では「成果物の検証役」）。
- 審査役：`interrogate` で、変更を敵対的に審査する。
- 確かめ役：指摘を直した後に、直しの差分を確かめる（直しが振る舞いを変えたとき）。
- 返す前の判定の子：スキルが求める確かめ方を満たしたかを、push・PR の前と返す前に判定する（スキルの本文では「監査役」とも呼ぶ）。

検証役・審査役・確かめ役・返す前の判定の子の 4 つを、この README ではまとめて「判定を任せる子」と呼ぶ。4 つとも読み取り専用で立つ。

bb-writ が立てる子が Fable を使えないときの動きは、[`delegate`](skills/delegate/SKILL.md) の「モデルと effort」に、確かめた範囲は[専用ログインの細部](docs/dedicated-login.md#子が-fable-を使えないとき)にある。

- 入口の本体：`conduct`（進め方の全文。入口が呼ぶ）。

- 手引き：`playbook-investigation`（読んで答える）・`playbook-bug`（不具合を直す）・`playbook-feature`（振る舞いを足す・変える）・`playbook-docs-skill`（文書・スキルを直す）・`playbook-verify`（確かめて返す。検証の条件の全文）・`playbook-deliver`（担当・記録・push や PR などの外部操作・PR のレビューへの応え方）・`playbook-parallel`（タスクごとの作業場所の確保・再開・統合・片付け）・`playbook-session-pickup`（続きを引き受ける）・`playbook-pause-safely`（安全に止める）・`playbook-eval`（スキルや設定の変種を同じ依頼で走らせ、目隠しで比べる）。
- 委任と審査：`delegate`（別系統の CLI の起動）、`interrogate`（2 系統の審査役）。
- 検証：`create-verification-skill`（対象のリポジトリに検証スキルを作って 1 回通す）、`create-formal-verification-skill`（順序・途中の死・再開の約束を全部の順序で確かめる検査を作る。pstack の同名のスキルの考え方から書き直した）、`create-property-test-skill`（入力の形・文字コード・大きさの約束を、揺れの一覧を組み合わせた多数の入力で確かめるプロパティテストを作る）。
- 学び：`reflect`（振り返って行き先へ送る）、`correct`（繰り返す誤りを起こせなくする）。
- 探索：`unknowns`（実装前に、盲点の洗い出しや案の比較をする）。進め方の全文は本体 `explore` にある。使い方は[スキルの使い方](docs/skills.md)の「3. unknowns（実装の前の探索）」にある。
- 原則：1 本ずつ別のスキル `principle-*`（18 本）。本体の「原則の索引」から、仕事の局面に当たるものだけを呼ぶ。
- 守りの hook（Claude Code。`scripts/push_guard.py`）：入口 `bb-writ` か本体 `conduct` を呼んだセッション（launcher で立てる子は含まない）で、関門（push・PR の前の照合。`work.py op run`）を通さない普段の書き方の `git push`・`gh pr create`・`gh pr merge`・`gh release create` を拒否する。探索の入口 `unknowns` だけを呼んだセッションは、対象でない。範囲と止めない書き方は `scripts/push_guard.py` の docstring にある。Codex と Grok Build では何も止めない。Antigravity CLI は hook を読み込まない（関門を通さずに外へ出さないことは、入口のスキルの文が求める）。

## 任意機能の準備

push・PR まで頼む場合と `delegate`・`interrogate`・`reflect`・`playbook-eval` を使う場合は、[前提](#前提)に加えて、ここの準備が要る。bb-writ は、実装を任せる書く子（Claude Code。Codex では最も難しい種類の依頼。Grok Build と Antigravity CLI の入口は、書く子を立てない）と、判定を任せる子（検証役・審査役・確かめ役・返す前の判定の子）を CLI の別プロセスとして起動する。その子は、普段のログインでなく、bb-writ だけが使うログイン（専用ログイン）で動く。分けるのは、子の使った量を普段の作業と区別し、普段の設定（個人の指示・hook・プラグイン）を子に混ぜないため。

何を用意するか：

- push・PR だけなら、使っている CLI の専用ログインがあれば足りる。返す前の判定の子を、使っている CLI と同じ CLI で起動するため。Claude Code なら、下の dotenvx と、Linux・WSL2 では `bwrap`・`socat` も要る。
- 手元の作業だけでも、実装を書く子に任せるには、使っている CLI の専用ログインが要る（Claude Code なら、上の項と同じく dotenvx と、Linux・WSL2 では `bwrap`・`socat` も）。無ければ、入口が自分で書く。
- `interrogate` の別系統の審査役と、`playbook-eval`・`reflect` の別系統の読み手には、もう 1 つの CLI（Claude Code・Codex・Grok Build・Antigravity CLI のどれか）とその専用ログインが要る。

専用ログインが無いまま push・PR を頼むと、bb-writ は返す前の判定の子を起動できず、push・PR は拒否される。手元のブランチへの統合は、専用ログインが無いせいでその子を起動できなかった記録で通る。ただし、用意しかけた設定（`.env` はあるが、鍵の `.env.keys` や dotenvx が無い、など）で起動できなかった記録では通らないので、用意を終える。拒否の文と、子を起動できなかったときの返答に、この節が出てくる。用意したら、同じセッションでもう一度頼めばよい（bb-writ は子を起動するたびに専用ログインの置き場を見る）。Claude Code では、動いている指揮者に直接打つか、入口を呼び直す。

### Claude Code の専用ログイン

[dotenvx](https://dotenvx.com/docs/install) を入れてから、次を順に実行する。トークンは暗号化した `~/.config/bb-writ/.env` に置き、復号の鍵は同じ場所の `.env.keys` に置く。bb-writ は子を起動するときだけ、dotenvx でトークンを子の環境に渡す。

```sh
mkdir -p -m 700 ~/.config/bb-writ
claude setup-token
```

`claude setup-token` の案内に従ってログインすると、長期のトークンが表示される（Claude の契約が要る）。表示されたトークンをコピーしておく。

次の 1 行を実行すると、何も表示されない入力待ちになる。そこにトークンを貼って Enter を押す。トークンをコマンド行に書かないので、シェルの履歴に残らない（bash・zsh で動く）。

```sh
IFS= read -rs T
```

続けて、次を実行する。

```sh
dotenvx set CLAUDE_CODE_OAUTH_TOKEN "$T" --no-native -f ~/.config/bb-writ/.env -fk ~/.config/bb-writ/.env.keys; unset T
```

2 つを 1 度に貼らない。`read` が 2 行目を入力として読み、その後に貼ったトークンがコマンドとして実行されて、履歴に残る。

`--no-native` を省かない。dotenvx 2.25 以降は、OS の secret store（macOS のキーチェーンなど）が使えると、鍵を `.env.keys` でなくそこに置くことがある。そこに置かれると、bb-writ は鍵を見つけられず、子を起動しない。`--no-native` は 2.25 より前のバージョンでも通る（1.75.1・2.24.1 で確かめた）。

Linux・WSL2 では、子の Claude Code が OS の sandbox（bubblewrap）の中で動き、sandbox を起動できなければ子は起動しない。`command -v bwrap socat` を実行し、どちらかが出なければ入れる（Debian・Ubuntu では `sudo apt install bubblewrap socat`）。macOS では要らない。

できたかを確かめる。まず、鍵のファイルがあるかを見る。

```sh
ls ~/.config/bb-writ/.env.keys
```

見つからなければ、鍵が secret store に置かれている（`--no-native` を付けずに置いた）か、鍵のファイルが消えている。`.env` を残したまま置き直しても鍵のファイルはできないので、`rm ~/.config/bb-writ/.env` で消してから、`IFS= read -rs T` からやり直す（トークンが手元に無ければ、`claude setup-token` から）。

鍵のファイルがあれば、専用ログインで 1 回問い合わせる。

```sh
CLAUDE_CONFIG_DIR=~/.config/bb-writ/claude-home env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN dotenvx run -q -f ~/.config/bb-writ/.env -fk ~/.config/bb-writ/.env.keys -- claude -p "ok とだけ返して" --model haiku < /dev/null
```

`ok` と返れば、専用ログインで動く。先頭の `env -u` は、シェルにある API キーを外す（キーがあると、トークンより先に使われる。launcher も子に渡さない）。`Failed to authenticate. API Error: 401` で終われば、トークンが違うので、`claude setup-token` からやり直す。`claude auth status` は、トークンが無効でも `"loggedIn": true` を返すので、確かめに使わない。

`~/.config/bb-writ/claude-home` は、子の Claude Code の設定と会話記録の置き場で、初めて使うときにできる。

トークンは、`claude setup-token` でログインしたアカウントのもので、普段のログインを切り替えても変わらない。Claude のアカウントを切り替えたら、専用ログインのトークンも作り直す。作り直すには、上の `claude setup-token`・`IFS= read -rs T`・`dotenvx set …` の 3 つを、もう一度順に実行する。`.env` の値は置き換わる（dotenvx 2.36.0 で確かめた）。その後、上の確かめの問い合わせをもう一度実行する。

専用ログインだけが利用枠の上限で断られ、同じ時刻の普段のログインには枠が残っていたことがある。トークンを作り直すと通った。前のトークンが別のアカウントのものだったかは、確かめていない。

bb-writ は Claude Code の子を起動する前に、専用ログインのトークンの組織と、bb-writ を呼んだ環境の Claude Code のログインの組織を比べる。違えば、子の記録に案内を出す。違っても、確かめられなくても、起動は止めない。結果の見方と、この確かめが守らないことは[トークンの組織の確かめ](docs/dedicated-login.md#トークンの組織の確かめ)にある。

### Codex の専用ログイン

```sh
mkdir -p -m 700 ~/.config/bb-writ ~/.config/bb-writ/codex-home
CODEX_HOME=~/.config/bb-writ/codex-home codex login
```

置き場を先に作る。`CODEX_HOME` の指す場所が無いと、Codex は「path does not exist」で止まる。

確かめるには `CODEX_HOME=~/.config/bb-writ/codex-home codex login status` を実行し、`Logged in` で始まる行が出ればよい。

この専用ログインに bb-writ を入れるかは任意。入れると、子のスキルの一覧に bb-writ が出る。入れるときは、[インストール](#codex)の 2 つのコマンドの先頭に `CODEX_HOME=~/.config/bb-writ/codex-home` を付けて実行する。

入れた写しは、bb-writ を更新しても自分では新しくならない。写しが起動する側の bb-writ と中身で違うと、bb-writ は自分で入れ直してから起動する。このとき、専用ログインの marketplace の登録を、起動する側の bb-writ の置き場に付け替える。GitHub から入れた登録も、手元のディレクトリの登録に置き換わる。登録を読めないときなどは、起動せずに入れ直すコマンドを示す。条件は [`delegate`](skills/delegate/SKILL.md) の「Codex」の「プラグイン」にある（付け替えと入れ直しのコマンドは Codex CLI 0.174.0 で確かめた）。

### Grok Build の専用ログイン

```sh
mkdir -p -m 700 ~/.config/bb-writ ~/.config/bb-writ/grok-auth
GROK_HOME=~/.config/bb-writ/grok-auth grok login
```

Grok Build には、ログインの状態を見るコマンドが無い（`grok --help` の一覧で、ログインに関わるのは `login` と `logout` だけ。`grok usage` は、この使い方では「can't show your plan's usage here yet」で終わる）。`~/.config/bb-writ/grok-auth/auth.json` ができていればよい。認証が通らないと、子は「Not signed in」で終わる。そのときは同じコマンドでログインし直す。

### Antigravity CLI の専用ログイン

```sh
mkdir -p -m 700 ~/.config/bb-writ ~/.config/bb-writ/agy-home
env -u DBUS_SESSION_BUS_ADDRESS HOME=~/.config/bb-writ/agy-home agy
```

Antigravity CLI には、ログインの置き場を移す環境変数が無いので、`HOME` を付け替えて分ける。`env -u DBUS_SESSION_BUS_ADDRESS` は、トークンを OS の鍵束でなく `HOME` の下のファイルに置かせる（bb-writ の子は鍵束を使わない）。表示に従ってログインする。`~/.config/bb-writ/agy-home/.gemini/antigravity-cli/antigravity-oauth-token` ができていればよい。bb-writ の Antigravity CLI の子は、読み取り専用の子（判定を任せる子）だけ。

呼び出し方の詳細は [`delegate` の手引き](skills/delegate/SKILL.md)にある。

### 場所ごとに使う CLI を絞る

Git の設定 `bb-writ.hosts` に CLI の名前を並べると、bb-writ は子に任せる対象のディレクトリでこの設定を読み、並べた CLI の子だけを起動する。Git の設定なので、全体・リポジトリごと・ディレクトリごとに切り替えられる。

値は `claude`・`codex`・`grok`・`agy` を空白かカンマで区切って並べる。設定が無い場所では、どの CLI の子も起動する。値が空か、知らない名前を含むときは、その場所ではどの CLI の子も起動しない。

全体で Claude Code だけにするなら `git config --global bb-writ.hosts claude`、戻すなら `git config --global --unset bb-writ.hosts` を実行する。1 つのリポジトリだけなら、そのリポジトリの中で `--global` を付けずに実行する。

ディレクトリごとに分けるときは、Git の `includeIf` を使う。次の例は、`~/work/` の下のリポジトリでだけ Claude Code にする。

```sh
git config --file ~/.gitconfig-work bb-writ.hosts claude
git config --global includeIf.gitdir:~/work/.path ~/.gitconfig-work
```

`includeIf "gitdir:"` が効くのは Git のリポジトリの中だけで、Git の外のディレクトリでは、`includeIf` を通さずに書いた値（`--global` で書いた値など）だけが効く。効いている値と、それを書いたファイルは `git -C <リポジトリ> config --show-origin bb-writ.hosts` で分かる。

許していない CLI の子は起動せず、`unavailable` の記録に理由（`bb-writ.hosts が codex を許していない` など）を書いて返す。入口は、別の CLI に審査を頼めない場所と同じく、許した CLI の子で審査と判定を進める。手元のブランチへの統合が数えるのは、許した CLI で起動した判定の子の記録で、この `unavailable` の記録は数えない（専用ログインが無くて起動できなかった記録とは扱いが違う）。

## 開発

この節は、bb-writ 自体を直す人向け。

- 手元の作業ツリーを Claude Code で試すには、配布版の代わりに `claude plugin marketplace add <このリポジトリのパス>` で登録する。作業ツリーへの編集は、次のセッションか `/reload-plugins` で反映する。
- 置き場：スキルは `skills/<名前>/SKILL.md`（上の一覧と同じ名前）。補助スクリプトは `scripts/launch.py`（別系統の CLI の起動と報告の検査）と `scripts/work.py`（担当の貸し出しと外部操作の記録）で、標準ライブラリだけを使う。
- 必要な内容は、すべて SKILL.md の本文に入れる。プラグイン内の別ファイルを読ませると、Claude Code が承認を求めるため。
- 並行開発の仕組み（作業場所の分離・再開・統合・片付け）を変えたときは、このリポジトリの検証スキル `verify-parallel`（`.agents/skills/verify-parallel/`。Claude Code は `.claude/skills/` の symlink から読む）で、実際の CLI を使って確かめる。配布物（`skills/`）には含めない。
- テスト：`python3 -B tests/run.py`（テストごとに別のプロセスで並べて回す。順に回すなら `python3 -B -m unittest discover -s tests -t .`）。入力の形のプロパティテスト（`tests/test_properties.py`）は Hypothesis を使い、無ければ飛ばす。入れるときは `pip install -r tests/requirements.txt`（テストだけの依存）。
- トークン・認証情報を画面・ログ・会話に出さない。子は bb-writ 専用のログインを使う（[`delegate` の手引き](skills/delegate/SKILL.md)）。
- 対象のリポジトリを増やすたびに bb-writ 自身を直さない。対象に固有のことは、対象のリポジトリの中で解く。

## 生い立ち

bb-writ は [cc-rite-workflow](https://github.com/B16B1RD/cc-rite-workflow)（rite）の後継。rite は Issue を起点に、仕様・実装・レビュー・PR を固定の工程で回していた。作者は rite を使い続けるうちに、生成 AI で作る時代に旧来の工程をなぞることに疑問を持ち、開発の進め方そのものを見直した。その際、[@poteto](https://x.com/poteto)（Lauren Tan）氏の [pstack](https://github.com/cursor/plugins/tree/main/pstack) の考え方に共感し、rite で得た知見と pstack を参考に CLI ハーネスで動くスキルのプラグインとして作り直した。

- **rite から**：子への委任の範囲と実効設定の記録、専用ログイン、根拠に基づく報告。中断・訂正・外部操作（push・PR・マージ）の記録と照合。Issue の書式・固定の工程・対象の登録は捨てた。
- **pstack から**：原則のうち 12 本（CLI ハーネス向けに日本語で書き直した。残る 6 本は作者の原則）、入口が依頼を読んで手引きを選ぶ形、`correct`・`create-verification-skill`・`create-formal-verification-skill`・`interrogate`・`reflect` の考え方。出典と著作権表示は [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
- **pstack と違うところ**：pstack の一部の機能が使う Grok Bot（webhook で起動するボット）と、Cursor 専用の機能（bugbot・automations など）を前提にしない。別系統のモデルによる判断・作業の継続・権限を、Claude Code・Codex・Grok Build の正式な実行・再開・プラグインの機能と薄い補助コードで成り立たせる。

## ライセンス

MIT（[`LICENSE`](LICENSE)）。pstack をもとにした部分の著作権表示とライセンス文は [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
