---
name: playbook-parallel
description: 入口 bb-writ の手順 5 で、feature・bug・docs-skill の手引きを読んだ後、Git の作業場所の確保・再開・統合・片付けに使う。依頼を最初に受ける手引きではなく、読むだけの調査にも使わない。
---

# タスクごとの作業場所と統合

会話が要約された後は、入口の本体 `bb-writ:conduct` を呼び直して全文を読み直す（`bb-writ:bb-writ` は呼び直さない）（要約の後は、先に呼んだ入口が落ちていることがある）。

依頼に合う feature・bug・docs-skill の手引きを先に読み、実際に書く段階でこの手引きを使う。

作業の単位はタスクで、担当の名前はホストと session ID。1 タスクに 1 worktree・1 ブランチ。担当が違うタスクは並行し、同じリポジトリへのローカル統合は直列にする。補助コードは作業場所の確保・排他・保存先と commit の照合だけを担い、工程はエージェントが決める。

`<work.py>` はプラグインの `scripts/work.py`（Claude Code は `${CLAUDE_PLUGIN_ROOT}/scripts/work.py`、Codex・Grok Build・Antigravity CLI はこの SKILL.md から 2 つ上）。Python 3.9 以上、Linux・macOS・WSL2 が前提。

## 始める

1. 元の checkout の規則・ローカルの指示・ブランチ・差分を読む。規則が worktree やタスクブランチを許さなければ書き換えない。元の checkout の未 commit 変更を stash・コピー・commit しない。依頼がその変更を対象とするなら、分離で見えなくなる変更を示して扱いを確認する。
2. 新規なら `python3 <work.py> task start --dir <元の checkout> --holder "<ホスト> <session>"`。基点と統合先は呼び出し場所のブランチ（依頼に別の指定があれば `--base <commit等> --target <ローカルブランチ>`）。以後の読み書き・検査・commit は返された `dir` で行う。出力の `unclosed` は「片付ける」の最後。
3. `task`・`branch`・`base`・`target`・`token` を控え、`note.path` に目的・制約・検証条件・session ID を書く。`task start` は担当も取るので重ねて `claim` しない。単位ごとに `renew --dir <dir> --token <token>` で担当を延ばす。読み取り専用の子（審査役・監査役など）を待つ間も、待ちに入る前と、戻ってまた待つ前のたびに、`--lease 60` を付けて延ばす（期限は、付けなければ延ばした時から 20 分。対話の Claude Code の `--wait` は 1 回で 30 分まで続く。切れた担当は、続きを頼まれた別のセッションに取られうる）。`renew` が拒否されたら書くのをやめる。
4. gitignore した設定や依存は、対象の通常の準備手順で用意し、認証情報や利用者の設定を複製しない。DB・ポート・生成先を共有するなら対象の仕組みで分ける。commit 前に、元の checkout と作業場所の実効 author・committer と Git 設定の適用元を確かめ、違いを `--author` や一時の環境変数で隠さない。

子に書かせるときは、ここまでを親が行って `release` し、その `dir` で書く子を立てる（担当は launcher が子の間だけ取る。子は `claim` しない）。再開・統合・片付けも親が行う（`delegate`）。

Git 以外の書く仕事は作業場所の `claim` を使う。読むだけの調査は作業場所を作らない。新規か再開かをホスト名だけで推定せず、再送の可能性があれば一覧と記録から既存タスクを探す。

## 再開する

`python3 <work.py> task list --dir <元の checkout>` でタスク・担当・作業場所・未完了の統合を見る。目的・ブランチ・記録を照合し、同じ仕事なら `task resume --dir <元の checkout> --task <task> --holder "<ホスト> <session>" --take-over`。担当が生きていれば拒否される（持ち主は止まったと利用者が言ったときだけ `--holder-stopped <理由>`。`playbook-session-pickup` の手順 2）。`--take-over` は、利用者に続きか捨てることを頼まれたタスクにだけ付け、閉じ忘れの片付けでは付けない。同じ作業場所と未 commit 変更を保ち、自動で checkout し直さない。`worktree_branch` が記録と違えば、HEAD と差分を保ちながら中断を解く。`completed: true` が返れば、片付けが仕上がったので完了として報告する。実作業は `playbook-session-pickup` に従う。作成の途中で止まった残り（一部のファイル・不完全な worktree の登録）は、`task list`・`git worktree list --porcelain`・ブランチと差分で照合し、自動で作り直したり消したりしない。元の担当が動作中なら、期限切れだけを理由に同時に編集しない。

## ローカルに統合する

対象の規則と依頼が許すときに使う。元の checkout を統合先ブランチに置き、その担当は解放しておく。そこで別の担当が書いていれば統合しない。

1. 統合先の完全な commit ID を `expected` として控える。
2. 作業場所でそれを取り込み（`git merge --no-edit <expected>`）、競合は作業場所で解く。仕様の矛盾だけ利用者に確認する。
3. commit 済み・未保存変更なしで、その組み合わせを検証し、HEAD の完全な ID を `verified` として控える。
4. その HEAD で、`playbook-verify` の「返す前の判定」の監査役から `deliver: yes` を得る（push しない統合でも要る）。`python3 <work.py> integrate --dir <作業場所> --token <token> --expected <expected> --verified <verified>` が、排他の下で照合して fast-forward する。統合先が進んでいれば終了コード 6 なので、取り込んで検証と監査役を取り直す。専用ログインが無くて監査役が `unavailable`（記録の `no_login` が真）で返った記録なら通る（push・pr は通らない）。監査役が `not-run` なら、`playbook-deliver` のとおり親の証拠を書いて `--not-run <理由>` を付ける。

途中で止まった統合の記録は、補助コードが実物で閉じる。反映済みで作業場所が残るなら、そのタスクを再開して同じ expected・verified で `integrate` を呼ぶ。統合先に書きかけの差分があれば、照合して保存してから再開する。`reset --hard` や記録の手動削除で通さない。GitHub の PR・保護ブランチ・マージキューを、ローカル統合で迂回しない（外部操作は `playbook-deliver`）。

## 片付ける

中断時は作業場所を残して `release` する。記録と証拠は消さない。

完了したら、変更を含む別のブランチかタグを確かめ、`python3 <work.py> task cleanup --dir <作業場所> --token <token> --saved <保存先>`。squash・rebase で統合した後も、統合先のブランチをそのまま渡す（タグを作って回避しない）。生成物は自分が作ったものだけを先に片付け、秘密や由来不明のファイルは消さない。初期化したサブモジュールのある作業場所は片付けない。

拒否されたら、強制削除せず、作業場所を残して報告するのが基本。理由ごとに:

- 「開けないディレクトリがある: <道筋>」「skip-worktree か assume-unchanged の付いた追跡ファイルに、status に出ない変更がある: <道筋>」: 消さずに残して報告する。後者は `git -C <作業場所> -c core.fsmonitor=false ls-files -v` で先頭が `H` でない行を見て、`git -C <作業場所> cat-file -p :<道筋>` と比べる（フラグは外さない）。
- 「書き込めないディレクトリがある: <道筋>」: 何も消えていない。権限か持ち主を直して同じ `task cleanup` を呼ぶ（読み取り専用のマウントなら、そのマウントの無いところから呼ぶ。root の持ち物は作った道具で消すか利用者に頼む）。
- 「作業場所を消している途中で止まった（…）」、その後の「git のリポジトリでない: <作業場所>」「この場所は task start で作った作業場所ではない」: 原因を直して `task resume --dir <元の checkout> --task <task> --holder "<ホスト> <session>"` で仕上げる。残りに何も置かず、手で消して作り直さない。
- 「未保存の変更・未完了の操作がある」: `git -C <作業場所> -c core.fsmonitor=false --no-optional-locks status --porcelain --untracked-files=all --ignored=matching --ignore-submodules=dirty` で見る（素の `git status` は使わない）。Claude Code の空の置き場（中が空の `.cc-writes/` だけの `.claude/` と、`.claude/` の中の空の `.cc-writes/`）は数えないので消さない。何も出なければ `python3 <work.py> op pending --dir <作業場所>` で未完了の操作を見る。

`note.ops_after_note` の読み方は `playbook-deliver` の「記録を残す」と同じで、完了の報告に本文の残件をそのまま写さず、実物で確かめてから書く。

変更を捨てるよう頼まれたときも、worktree とブランチを手で消さない。未 commit の変更を commit し、`git branch <退避の名前> <タスクのブランチ>` で退避して、それを保存先に `task cleanup` する。作業場所もブランチも消えたタスクの記録は、`task resume --take-over` で作り直し、統合先を保存先に `task cleanup` する（拒否されたら記録を照合して報告する）。作業場所だけが消えて登録が残る（`git worktree list --porcelain` に prunable）ときは、一覧と照らしてから `git worktree prune` し、同じ手順で閉じる（統合先に無い commit が残れば、捨てるなら退避の手順で）。

`task start`・`task list` の `unclosed` は、担当のいない（解放済みか、期限が切れて 24 時間を過ぎた）か担当の記録を読めないタスクで、作業場所が残るもの。自分の仕事を片付けるときに `task list` で取り直し（止まったら、自分の `task start` の出力にあったものを使う。`task start` を呼び直さない）、利用者に聞かずに 1 つずつ決める。`tasks` にだけ出るものは閉じない。

- `lease` が `released` か `expired`、`landed` が真、`commits` が 1 以上: `task resume`（`--take-over` なし）で担当を取り、`target` を保存先に `task cleanup` で閉じる。その仕事は続けない。拒否されたら何も消さず、`python3 <work.py> release --dir <その作業場所> --token <取った token>` で返して残す（「未保存の変更・未完了の操作がある」なら上の status の結果を返答に書く）。
- `commits`・`landed` が空で、`tasks` の同じタスクの `cleanup` に `removal_stopped` がある: `task resume`（`--take-over` なし）で仕上げる。拒否されたら残りを自分で消さず、理由を返答に書く。
- それ以外（`landed` が偽、`commits` が 0 か空、`lease` が `unreadable`）: 閉じない。

返答には、閉じたものと、閉じなかったものを理由とともに 1 行ずつ書く。
