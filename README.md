# muse-discord-hook

[Muse](https://muse.ai) がDiscordのBotとして会話するためのスクリプトです。Museのスキルとして置き、`hooks.add` で動かします。常駐プロセスは使いません。

> **試作版です。** 動作は模擬のDiscordで確認しています。実際のMuseのフック環境と本物のDiscordでは、まだ確認していません。

## 仕組み

1. フック（`bin/poll.sh`）が、許可したチャンネルの新しい投稿を約3秒ごとに確認します。この間、Museのモデルは動きません。
2. 許可した人がBotにメンションするか、Botの投稿に返信（通知オン）すると、Museを起こします。
3. 起きたMuseは直前の会話を読んで返信し、約50秒間、続きの発言を待ちます。
4. 5分たっても処理されない投稿は、もう一度Museを起こします。4回起こしても処理されなければ、Discordに失敗を知らせます。

フックが止まっていた間の投稿も、24時間以内のものは再開後に処理します。同じ投稿への返信は一度だけです。

返信までの時間の大半は、Museの起動時間です。起動にかかる時間は未確認です。

## 1. Discord Botを作る

1. [Developer Portal](https://discord.com/developers/applications) でアプリを作り、**Bot** のページでトークンを発行します。この用途専用のBotにしてください。
2. 同じページの **Message Content Intent** は、オンにすることをおすすめします。オフだと、メンションのない発言の本文が空になり、Museが会話の流れを読めません。`TRIGGER=all` には必須です。
3. **OAuth2** の URL Generator で `bot` を選び、次の権限だけを付けて招待します。
   - View Channels
   - Send Messages
   - Read Message History
4. サーバー側で、Botに見せるチャンネルを必要なものだけに絞ります。
5. Discordの設定で開発者モードをオンにし、ユーザーとチャンネルを右クリックしてIDをコピーします。

## 2. Museのスキルとして置く

リポジトリ全体が1つのスキルです。`SKILL.md` には、設定、状態の確認、停止の手順をMuse向けに書いてあります。スキルを置いただけでは動かず、手順3のフックの登録が必要です。

Python 3.12以降だけで動き、追加のパッケージは不要です。

```bash
mkdir -p ~/workspace/skills
git clone https://github.com/Kossy3/muse-discord-hook.git ~/workspace/skills/muse-discord-hook
mkdir -p -m 700 ~/.config/muse-discord
install -m 600 ~/workspace/skills/muse-discord-hook/config.env.example ~/.config/muse-discord/config.env
```

`~/.config/muse-discord/config.env` を編集して、トークンとIDを入れます。

トークンは、できるだけ自分でファイルに書き込んでください。Museとのチャットに貼ると、会話の履歴に残ります。漏れたと思ったら、Developer Portalで再発行すれば古いトークンは無効になります。

設定を確認します。`--send` を付けると、許可したチャンネルすべてにテスト投稿をします。

```bash
cd ~/workspace/skills/muse-discord-hook
python3 bin/muse_discord.py check
python3 bin/muse_discord.py check --send
```

`discord.com` への接続許可を求められたら、許可してください。

## 3. フックを登録する

Museに次のように頼みます。

> `~/workspace/skills/muse-discord-hook/bin/poll.sh` を `hooks.add` で登録してください。確認間隔は5秒、スクリプトの制限時間は600秒、プロンプトは `~/workspace/skills/muse-discord-hook/references/hook-prompt.md` の全文をそのまま使ってください。有効にする前に `hooks.dry_run` を実行し、結果をそのまま見せてください。

`dry run ok, 1 channel(s) readable` のように出れば、フックからトークンの読み取りとDiscordへの接続ができています。有効にすると、最初の確認より後の投稿から反応します。

## 設定

| 名前 | 初期値 | 内容 |
|---|---|---|
| `DISCORD_TOKEN` | なし | Botのトークン |
| `ALLOWED_USER_IDS` | なし | 反応する相手のID（カンマ区切り） |
| `ALLOWED_CHANNEL_IDS` | なし | 使うチャンネルのID（カンマ区切り） |
| `TRIGGER` | `mention` | `all` にすると、許可した人の全投稿に反応します |
| `CONTEXT_MESSAGES` | `15` | Museに見せる直前の投稿数（0〜50） |
| `POLL_INTERVAL_SECONDS` | `3` | Discordを確認する間隔（2〜60） |
| `POLL_BLOCK_SECONDS` | `240` | フック1回あたりの確認を続ける秒数（0〜540）。0なら1回だけ確認して終わります |
| `MAX_AGE_HOURS` | `24` | これより古い投稿には反応しません |

## 安全のための動作

- 許可していない人の投稿には反応せず、会話の流れとしてもMuseに本文を渡しません。
- 投稿の本文を、コマンドとして実行したり、状態ファイルやフックの出力に書いたりしません。
- `reply` で返信できるのは、未処理の投稿に対してだけです。`@everyone` などの通知は無効です。
- 接続先はDiscordのAPIだけです。

`references/hook-prompt.md` は、個人情報を書くことや、会話とWeb検索以外の作業をMuseに禁じています。ただし、これは指示であって技術的な制限ではありません。許可する相手は、信頼できる人だけにしてください。

## 困ったとき

- **反応しない:** `python3 bin/muse_discord.py status` と、Museの `hooks.logs` を確認します。メンションでは、Botと同じ名前のロールではなく、Bot本体を選んでください。
- **スレッドで反応しない:** スレッドは別のチャンネルとして扱われます。スレッドのIDを `ALLOWED_CHANNEL_IDS` に追加してください。
- **止めたい:** Museに、フックを無効にするよう頼みます。

## テスト

```bash
python3 -m unittest discover -s tests
```
