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

## 始め方

1人につき1つ、自分のDiscord Botを作り、自分のMuseで動かします。スキルのzip（`muse-discord-hook.zip`）をMuseのチャットに添付すると、残りはMuseが順番に案内します。

添付だけで始まらないときは、「設定して」と送ってください。

自分でする作業は4つです。

1. [Developer Portal](https://discord.com/developers/applications) でBotを作り、トークンをコピーします。
2. Museが開く専用の入力画面に、`Bot ` に続けてトークンを入れます。**チャットには貼らないでください。**
3. Museが出す招待リンクを開き、Botをサーバーに入れます。
4. 使うチャンネルと、話してよい相手を選びます。

ユーザーIDやチャンネルIDを調べたり、VMのファイルを編集したりする必要はありません。トークンが漏れたと思ったら、Developer Portalで再発行すれば古いトークンは無効になります。

Botに必要な権限は、View Channels、Send Messages、Read Message Historyの3つです。招待リンクはこの3つだけを求めます。Python 3.10以降だけで動き、追加のパッケージは不要です。

### トークンの保管

トークンはMuseの安全な保管場所に入り、このスクリプトは代わりの値だけを使います。フックからこの仕組みを使えるかは、まだ確認できていません。使えなければ、トークンをファイルで渡す方法に切り替えます。その場合、トークンはMuseのVM内に保存されます。

## 設定

Museに頼めば変更できます。値は `~/.config/muse-discord/config.env` に保存されます。

| 名前 | 初期値 | 内容 |
|---|---|---|
| `ALLOWED_USER_IDS` | Botの作成者 | 反応する相手のID（カンマ区切り） |
| `ALLOWED_CHANNEL_IDS` | なし | 使うチャンネルのID（カンマ区切り） |
| `DISCORD_TOKEN` | 空 | 安全な保管場所を使えないときだけ入ります |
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

## 配布用のzipを作る

```bash
git archive --format=zip --prefix=muse-discord-hook/ -o muse-discord-hook.zip HEAD
```
