# selfphoto

セルフホストできる写真管理ソフトです。
Tailscale 経由で公開します（バージョン: v.3.0.0 — `common.py` の `VERSION` で管理、
Web UI 左上に表示）。

依存は Python 3.10+ の標準ライブラリのみ（Pillow は推奨）。インストールスクリプト
`install.sh` 1 本で、任意の Linux 環境に `/opt/selfphoto` へ導入できます。

写真・サムネイル・DB はプログラム領域 (`/opt/selfphoto`) とは切り離し、
`/opt/lxd-data/selfphoto-data` 配下に置いています（写真データがワークスペース／配布物に
混入して誤ってアップロードされることがないようにするため）。
さらに写真の本体は `photo/` 配下に集約しているので、**バックアップは
`/opt/lxd-data/selfphoto-data/photo` だけをコピーすればよいです**。
サムネイル・プレビュー・DB は再生成可能なので、バックアップ・同期の対象外です。

## 構成

```
/opt/selfphoto/              # プログラム専用（データは置かない）
├── program/
│   └── selfphoto/
│       ├── common.py   # 設定・SQLite スキーマ
│       ├── exif.py     # 撮影日時の抽出（Pillow があれば高精度、無くても JPEG/TIFF は対応）
│       ├── ingest.py   # スキャン／サムネイル生成／SDカード等からの取り込み
│       └── server.py   # Web サーバ + Web UI
└── icon/              # ファビコン・apple-touch-icon（Web UI が配信）

/opt/lxd-data/selfphoto-data/   # 写真・サムネイル・DB（プログラム領域の外）
├── photo/                      # ★写真の本体（バックアップはこのフォルダだけ）
│   └── 2026/202609/20260911_/IMG_0001.jpg  # 年/年月/年月日_ フォルダに自動整理
├── thumbnail/2026/202609/20260911__IMG_0001_thumb.webp  # サムネイル（photo/ と同じ階層構造）
├── thumbnail-view/2026/202609/20260911__IMG_0001_view.webp  # ビューア用プレビュー（長辺1280px）
├── edit-photo/                 # 編集モードで保存した画像（サイドバー「編集写真」で表示）
├── selfphoto.db                # SQLite DB（WAL）
├── backup.json                 # バックアップ設定（パスワードを含むため 600）
├── sync_config.json            # 同期の役割・相手・時刻・結果
└── shrink_config.json          # 縮小編集・縮小ダウンロードの基準・サイズ
```

- ポート: 127.0.0.1:3360（tailscale serve で公開）
- 依存: Python 3.10+。Pillow（推奨, `apt install python3-pil`）。HEIC のデコードには
  `pillow-heif` が必要（無い場合はファイル日時で整理される）。
  バックアップ機能には `rsync` が必要（`install.sh` が自動導入を試みる）。

## インストール

### 必要要件

- Linux + systemd（systemd が無い環境でも手動起動は可能）
- Python 3.10 以上
- Pillow（推奨。無い場合はスクリプトが自動導入を試みる）

### 手順

初回:

```bash
cd /opt
git clone https://github.com/hirogura/selfphoto.git
cd selfphoto
sudo ./install.sh
```

2 回目以降（更新・再インストール）は `/opt/selfphoto` が既にあるため
`git clone` せずに `git pull` で更新してから実行する
（`git clone` すると `fatal: destination path 'selfphoto' already exists`
で失敗する）:

```bash
cd /opt/selfphoto
git pull
sudo ./install.sh
```

`install.sh` は次を行う:

1. root 権限チェック
2. python3 / Pillow の確認（無ければ apt / dnf / yum / apk / pacman / zypper で自動導入）
3. プログラム一式を `/opt/selfphoto/program` へ配置
   （DB はデータ領域にあるため、再実行＝アップデートになる）
4. 旧レイアウト（データ直下の年フォルダ）があれば `photo/` 配下へ自動移行
5. `/opt/lxd-data/selfphoto-data`（DB・写真・サムネイル・編集画像）を作成（既存データは保持）
6. systemd ユニット登録 + サーバ・タイマーを有効化して起動
7. tailscale 接続済みなら `tailscale serve --bg --https=3360` で自動公開
   （`SELFPHPHOTO_SKIP_TAILSCALE_SERVE=1` で無効化可）

配置先を変えたい場合:

```bash
sudo SELFPHPHOTO_HOME=/srv/selfphoto -E ./install.sh
```

systemd の無い環境では、ユニット登録をスキップして手動起動の手順を表示する。

### systemd ユニット

- `selfphoto-server.service` : Web サーバ（127.0.0.1:3360）
- `selfphoto-scan.timer`     : 10 分ごとにデータフォルダをスキャン
- `selfphoto-thumbs.timer`   : 5 分ごとに未生成サムネイルを処理

### tailscale serve で公開

`install.sh` が tailscale 接続済みの環境では自動で公開する
（`https://<tailnetアドレス>:3360/` → `http://127.0.0.1:3360`）。
手動でやり直す場合:

```bash
tailscale serve --bg --https=3360 http://127.0.0.1:3360
```

公開せずにインストールする場合:

```bash
sudo SELFPHPHOTO_SKIP_TAILSCALE_SERVE=1 -E ./install.sh
```

Tailnet 内の `https://<tailnetアドレス>:3360/` でアクセスできる。

特定マシンだけでなく tailnet 全体に公開する場合は:

```bash
tailscale serve --bg --https=3360,http://127.0.0.1:3360
```

## 使い方

```bash
cd /opt/selfphoto/program

# SD カード等から取り込み（Exif の日付で 年/年月/年月日_ へコピーして登録）
python3 -m selfphoto.ingest import /media/usb/DCIM

# すでに selfphoto-data に写真がある場合はスキャンして DB 登録
python3 -m selfphoto.ingest scan

# サムネイル生成（未生成のみ）
python3 -m selfphoto.ingest thumbs

# サーバ起動（開発・確認用。常時は systemd を使う）
python3 -m selfphoto.server
```

Web UI: 馴染みやすいレイアウト。左サイドバー（写真／編集写真／検索／同期／
バックアップ／インポート／複数選択／設定／ダウンロード／削除／アップロード。
写真・編集写真の右に件数を表示。検索時はサイドバーに検索欄が現れる。
左下に同期状態（ON/OFF・同期中・前回結果）とバックアップ監視状態を表示
（クリックでそれぞれの設定画面へ）。その下に「再起動」ボタン
— 押すと selfphoto-server.service を再起動、「アップデート」ボタン
— 押すと GitHub から最新版を取得して更新）、
上部ツールバーは無く、月見出しがそのまま先頭に吸着する
新しい順のタイムライン（月見出し＋日付見出し＋グリッド）、
右端のスクロールインジケータ（年月バー・クリックでジャンプ、スクロール中は
 見ている年月フォルダを表示）、ドラッグ＆ドロップ／複数ファイル一括アップロード
（対応形式: jpg/png/heic/webp/avif/tiff/bmp/gif と主要動画。
右下のアップロードマネージャに逐次表示 — ファイルごとの進捗・
処理中・完了／スキップ（重複）／エラー、全体バー・速度・残り時間、
キャンセル・失敗分の再試行・最小化に対応）、
  クリックで拡大（画面内に収まる縮小表示が既定。← → キーで前後移動、動画は再生。
   写真は左レールの「拡大」「縮小」ボタン（`+` / `-` キー）でズーム可能。
   拡大表示中は画像のドラッグで表示位置を移動できる。
   ダブルクリックで一覧に戻る。
   左レールには上から拡大・％表示（クリックで画面に合わせる）・縮小・
   コピー／縮コピ／編集／縮編／削除／DL／縮DL／共有が並ぶ。写真は「編集」ボタンで編集モードに移行し、
    「縮編」ボタンは右クリックメニューの「縮小編集」と同じく設定した基準・サイズで縮小して編集モードに移行、
    「縮DL」ボタンは右クリックメニューの「縮小ダウンロード」と同じく設定した基準・サイズで縮小してダウンロード）。
   「共有」ボタンは写真ファイルを添付して OS の共有メニュー（iPhone の共有シート）を開く
   （共有が使える環境では表示時に元ファイルを先読みしておく）。
 コピーはクリップボードへ画像を書き込み（iPhone の Safari は PNG のみ
 対応のため、長辺2048に縮小した PNG としてコピー）。
 「縮コピ」は右クリックメニューの「縮小コピー」と同じく設定した基準・サイズで
 縮小した画像をクリップボードへ書き込む。

サイドバーのボタン:

- **インポート** : 押すと下に取り込み欄が表示される。
  上段の **取込** は既存の selfphoto-data からの取り込み
  （`python3 -m selfphoto.ingest scan` と同じ。インストールし直した時などに使う）。
  下段はサーバ上のフォルダを指定して **取込** を押すと
  `python3 -m selfphoto.ingest import` と同じ取り込みを実行する
  （いずれもバックグラウンド実行、結果は欄内に表示）
- **複数選択** : 選択モード。写真・日付フォルダ・月見出しの左上にチェックボックスが
  表示され、複数選択できる（見出しのチェックで配下をまとめて選択）。
  写真一覧をマウスでドラッグすると矩形範囲の写真をまとめて選択できる
  （選択モードでなくてもドラッグで選択でき、その際に選択モードへ移行する）。
  選択内容は個別チェックと同じ状態になり、ダウンロード・削除・右クリックの
  一括操作にそのまま使える。
  押すと下に **ダウンロード**・**共有**・**削除** が表示される（もう一度押すと解除）
- **設定** : 設定モーダルを開く。**縮小設定** で縮小編集・縮小ダウンロードの
  基準（**長辺**／**横**／**縦**）とサイズ（2048／1024／800／320）をプルダウンで指定。
  デフォルトは長辺 1024px。縦横比は常に維持し、指定より小さい画像は拡大しない。
  設定はサーバ側（`shrink_config.json`）に保存され、再読み込み後も維持される
- **ダウンロード** : 選択した写真をダウンロード。日付フォルダ・月見出しを
  明示チェックした場合はフォルダ単位で zip 圧縮、ファイル個別チェックの
  場合は全ファイル選択でも 1 枚ずつダウンロード
- **共有** : 選択した写真をまとめて OS の共有メニュー（iPhone の共有シート）へ
  渡す（ファイル名などのテキストは付けない。動画は対象外）
- **削除** : 選択した写真を削除（一覧・ファイル実体・サムネイル。確認あり）
- **アップロード** : ファイル選択からアップロード（ドラッグ＆ドロップも可）

メイン画面の右上には **撮影** ボタンがある。iPhone で開いて押すとカメラが
直接開き、撮った写真がそのままアップロードされてライブラリに入る
（ファイル名は撮影日時の `IMG_YYYYMMDD_HHMMSS` 形式。PC ではファイル選択になる）。

サムネイル一覧の右クリックメニュー（動画はダウンロード・削除のみ）:

- **左回転 / 右回転** : 90度回転し、サムネイルと元画像を修正。EXIF は維持して上書き保存
- **コピー** : 元画像をクリップボードへコピー
- **縮小コピー** : 設定した基準・サイズで縮小した画像をクリップボードへコピー（ビューア左レールの「縮コピ」と同じ）
- **編集** : 対象の画像で編集画面に移行
- **縮小編集** : 設定モーダルの縮小設定に基づき縮小して編集画面に移行（それより小さい画像は元のまま）
- **ダウンロード** : 元画像をダウンロード
- **縮小ダウンロード** : 設定モーダルの縮小設定に基づき縮小してダウンロード（それより小さい画像は元のまま）
- **削除** : 対象を削除（一覧・ファイル実体・サムネイル。確認あり）

## 画像編集

写真ビューアの右上「編集」ボタンで編集モードに移行（動画は対象外）。
高解像度の写真では、調整・フィルター・傾き補正の操作中は長辺1600pxの
低解像度コピーに適用して表示し、スライダーを離したとき・ツール切替・
保存・履歴記録の直前に元解像度へ適用し直す（保存結果は元解像度のまま）。
右側に編集ボタンを縦に表示：

- **左回転 / 右回転** : 押すたびに90度回転
- **傾き補正** : スライダー（-15〜+15度、0.1度刻み）で水平の傾きを補正。
  回転で四隅に余白が出ないよう、角度に合わせて自動でズームして埋める
- **フィルター** : フィルム調フィルター（ナチュラル / プロビア調 / ベルビア調 /
  アスティア調 / クラシッククローム調 / クラシックネガ調 / エテルナ調 /
  アクロス調 / セピア調）を選んで適用。ナチュラルで適用前に戻る。
  選択時は調整スライダーもその値の位置に連動し、そのまま微調整できる
  （アクロス調・セピア調のモノクロ／セピア化も微調整中は維持される）
- **調整** : 明るさ / コントラスト / ハイライト / シャドウ / 白レベル / 黒レベル /
  明瞭度 / かすみの除去 / 色温度 / 色合い / 色かぶり補正 / 自然な彩度 / 彩度 /
  周辺減光 / グレイン / ノイズ除去 / シャープネス / ソフトネスを
  1つのパネルにまとめ、全項目のスライダーを表示してリアルタイム調整
  （グレイン・ノイズ除去は 0〜+100、他は -100〜+100 で中央 0）。
  リセットボタンで全項目を 0 に戻せる。登録ボタンで今の調整値を
  名前付きの新規フィルターとして登録でき（同名は上書き）、フィルターパネルから
  選べるようになる（登録フィルターは右クリックで削除）。
  明るさは画像全体を（右で明るく）、シャドウは暗部のみ・ハイライトは明部のみ明るく（右で明るく）、
  白レベルは明部・黒レベルは暗部の端を押し上げ／押し下げ、
  コントラストは右で強調、彩度は右で濃く、自然な彩度は彩度の低い色ほど強く効き、
  色温度は右で高く（暖かく）、色合いは右でマゼンタ寄り（Lightroom と同じ向き）。
  色かぶり補正は画像全体の平均色がグレーになるよう RGB を揃え（グレーワールド方式）、
  右で補正を強め、左で色かぶりを強める。
  明瞭度は中間調中心の局所コントラスト（左で柔らかく）、かすみの除去は
  ダークチャネル方式で霧を差し引き（左でかすみを足す）、シャープネスは
  半径1のアンシャープマスク（0〜+100）、ソフトネスはレンズぼかし風
  （ボックスブラー3回重ねで円形に近いぼけ、滲みなし）で全体を
  ぼやけさせる（0〜+100。フィルムカメラ風にシャープネスを和らげる用途）。
  周辺減光は左で四隅を暗く・右で明るく、グレインはフィルム粒子風のノイズを足し
  （模様は画素位置で決まるため、かけ直しても変わらない）、
  ノイズ除去はエッジを残しつつ平滑化する
- **赤枠挿入** : ドラッグした範囲に角丸の赤枠。太さ 5 段階
- **矢印挿入** : ドラッグした方向・長さで赤矢印。太さ 5 段階
- **トリミング** : 画像上でドラッグして範囲選択。「比率維持」（元画像と同じ縦横比）
  ・「自由選択」・「4:3」・「3:2」・「16:9」。固定比率の選択中はその比率で選択される。「適用」で切り抜き
- **モザイク** : 筆ツールで塗った場所にモザイク。強度 5 段階・太さ 5 段階
- **ぼかし** : 筆ツールで塗った場所をぼかし。強度 5 段階・太さ 5 段階
  （選択中はカーソルが太さと同じ直径の円になる）
- **リサイズ** : 長辺・横幅・縦幅のいずれかを指定（縦横比は維持）。
  横幅プリセット 2048 / 1980 / 1280 / 1024 / 320 付き。
  トリミングとリサイズの「適用」ボタンはアクセント色で目立たせる
- **リネーム** : 拡張子より前のファイル名部分を変更（DB・サムネイルも追従）
- **1つ戻す** : 直前の操作を取り消し（最大20手前まで。筆操作は1ストローク単位）。
  サイドバー左下と、保存バーの「上書き保存」の左の両方にボタンがある
- **元画像と比較** : 保存バー左の「元画像と比較する」チェックボックスで、
  編集開始時の元画像を表示（チェックを外すと編集画面に戻る）
- **グリッド線** : 保存バーの「グリッド線」チェックボックスで、写真の上に
  三分割のグリッド線を表示（表示ズーム・回転・リサイズに追従）
- **顔ぼかし / 背景ぼかし** : 同じ LXD コンテナの [faceblur](https://github.com/hirogura/faceblur.git)
  （顔ぼかし・ポート3370）/ [bgblur](https://github.com/hirogura/bgblur.git)
  （背景ぼかし・ポート3371）を編集画面から iframe で使う。
  その時点の編集結果が渡され、加工後はサービス側の selfphoto 用ボタンで
  上書き保存 / 別名保存 / 編集フォルダに保存 ができる。
  ポート 3370/3371 は localhost のみのため selfphoto サーバーが
  `/blur/{svc}/` でプロキシする。未インストールの場合は確認のうえ
  そのコンテナに自動インストールする（git clone + install.sh。初回は数分）

保存方法（png→PNG・webp→WebP で元形式を維持、それ以外は JPEG で書き出し）：

- **上書き保存** : 元ファイルを置き換え（DB・サムネイルも更新）
- **別名保存** : 通常の取り込みとして新規登録（`元の名前_edit`＋元形式の拡張子）
- **編集フォルダに保存** : `edit-photo/` に保存。サイドバー「編集写真」で表示

## 同期（別PCとの写真同期）

サイドバー「同期」（または左下の同期状態）で、Tailnet 内の別PCで動いている
selfphoto と写真ライブラリを同期できます（予備機用途。同期先は1箇所のみ）。
相手PCも最新版の selfphoto に更新しておいてください。

- **役割** : 「同期元（送る側）」／「同期先（受ける側）」を選ぶ。保存すると
  相手側は自動で反対の役割に切り替わり、同期時刻も共有される
- **同期相手** : `tailscale status` で取得した Tailnet 内のマシン一覧から
  プルダウンで選択（API では URL を直接指定することも可）
- **同期時刻** : `HH:MM`（既定 03:00）。1日1回、この時刻以降に自動同期する。
  自動同期を実行するのは同期先のみで、データの流れは常に同期元→同期先の pull
  （push は行わない）。時刻を変更すると当日の同期済みフラグがリセットされ、
  すぐにテストできる
- **今すぐ同期** : 同期先は相手から取得（pull）し、同期元は相手に pull を指示する。
  完了・失敗の結果は相手から通知され、同期元の表示にも反映される
- **同期を停止** : 相手指定を外して自動同期を停止（相手側の指定も解除される）

同期対象は `photos` テーブルの行・`photo/` の原本・`edit-photo/` の原本のみです。
サムネイル・ビューア用プレビューは転送せず、受信側で再生成します。
転送はハッシュ比較による増分＋最大 32MB のチャンク分割で行い、
同期元に無い行・ファイルは受信側から削除（片方向ミラー）されます。
設定と結果は `/opt/lxd-data/selfphoto-data/sync_config.json` に保存されます。
自動同期が失敗した場合は 600 秒間は再試行を抑制します。

## バックアップ

サイドバー「バックアップ」で rsync によるコピー設定を行う
（[rsyncgui](https://github.com/hirogura/rsyncgui.git) と同じ方式）。
設定は `/opt/lxd-data/selfphoto-data/backup.json` に保存される
（パスワードを含むためパーミッション 600。リポジトリには含まれない）。

- **ソースフォルダ** : 既定は写真フォルダ全体。`photo/2026` のように絞っても可。
  `.upload-tmp/` は常に除外される
- **ターゲットフォルダ** : ローカルパスまたは SSH 有効時はリモートパス。
  「フォルダ確認」で存在確認。無い場合は自動作成（ローカル・リモートとも `mkdir -p`）
- **SSHリモート接続** : ホスト・ユーザー・ポート・鍵ファイル・パスワードを指定
  （パスワード認証には `sshpass` が必要。`install.sh` が自動導入する。鍵認証を推奨）。
  「接続確認」で SSH 疎通だけをテスト（接続エラー切り分け用）、「設定保存」で保存。
  `sshpass` が未導入の場合は「インストールしますか？」の確認後に自動導入し、再確認する。
  転送先のホスト鍵が変わった場合（REMOTE HOST IDENTIFICATION HAS CHANGED）は
  新しい指紋付きの確認表示を出し、転送先の実物と照合のうえ承諾されれば
  古い鍵の削除＋新規登録をして再確認する。
  apt update 失敗時もキャッシュのまま install を試し、失敗時は update スキップ再試行の
  確認表示と対処ヒント（Read-only 時の手動導入・鍵認証への切替など）を表示する。
  ただし systemd の ProtectSystem=strict によりサーバープロセスからは /usr・/var が
  read-only のため、そのままでは apt が動作しない。
  systemd 環境では制限なしの一時ユニット（`systemd-run + ProtectSystem=no`。
  更新機能の `/api/update` と同じ手法）で自動導入を試みる。
  systemd が無い環境では確認表示に出るコマンド（例: `sudo apt-get install -y sshpass`）を端末で実行する。
  失敗時は実行ユーザー・鍵・sshpass の診断と対処ヒントを表示する。
  注意: SSH を実行するのはサーバー本体（root）のため、ターミナルで使える鍵・
  `~/.ssh/config`・ssh-agent はそのままでは使われない。
  鍵認証の場合はサーバー用の鍵を作って転送先に登録し、鍵ファイルに絶対パスを指定する
  （例: `sudo ssh-keygen -f /root/.ssh/id_ed25519 -N ""` →
  `sudo ssh-copy-id -i /root/.ssh/id_ed25519.pub user@バックアップ先ホスト`）。
- **オプション固定** : `-r`（再帰） `-t`（時刻維持） `-u`（新しいもののみ）
  `-v`（詳細） `--progress`（進捗）
- **ミラーリング** : オンにすると `--delete` を付けて、ソースに無いファイルを
  ターゲット側からも削除する（既定 Off。ターゲットの不要ファイルを消すので注意）
- **コピー実行** : 今すぐコピー（バックグラウンド実行、状態表示で進捗確認）
- **監視開始** : rsyncgui と同じ2種類のモードがある
  - **間隔モード** : 保存・取込で写真が増えたら、選択した間隔（1/5/15/30/60分、
    既定5分）で自動コピー。変更がなければ実行しないため、保存のたびに
    全体走査する方式より軽い
  - **指定時刻モード** : `HH:MM` を複数・曜日を指定して、その時刻に自動コピー
  サーバー再起動後も設定どおり復帰する。Web以外（スキャン・CLI取込）で増えた分も
  検知する。設定の変更は保存時に即時反映される

## 設定（環境変数）

| 変数 | 既定値 | 説明 |
|---|---|---|
| `SELFPHPHOTO_PROGRAM_DIR` | `/opt/selfphoto/program` | プログラム配置先 |
| `SELFPHPHOTO_DATA_DIR` | `/opt/lxd-data/selfphoto-data` | DB・サムネイル等のデータの置き場所 |
| `SELFPHPHOTO_PHOTO_DIR` | `/opt/lxd-data/selfphoto-data/photo` | 写真の保存先（バックアップ対象） |
| `SELFPHPHOTO_THUMB_DIR` | `/opt/lxd-data/selfphoto-data/thumbnail` | サムネイル保存先 |
| `SELFPHPHOTO_VIEW_DIR` | `/opt/lxd-data/selfphoto-data/thumbnail-view` | ビューア用プレビュー（長辺1280px）の保存先 |
| `SELFPHPHOTO_EDIT_DIR` | `/opt/lxd-data/selfphoto-data/edit-photo` | 編集画像フォルダ |
| `SELFPHPHOTO_DB` | `/opt/lxd-data/selfphoto-data/selfphoto.db` | SQLite DB |
| `SELFPHPHOTO_HOST` | `127.0.0.1` | 待ち受けアドレス |
| `SELFPHPHOTO_PORT` | `3360` | ポート |
| `SELFPHPHOTO_MAX_UPLOAD_GB` | `20` | アップロード 1 リクエストの最大サイズ (GB) |

## API

- `GET /api/photos?limit=500&offset=0&month=202609` — 新しい順の写真リスト
- `GET /api/search?q=キーワード` — ファイル名・カメラ名・パスの部分一致検索
- `POST /api/upload` — multipart 一括アップロード（manifest フィールドで各ファイルの lastModified を渡せる。結果に `duplicate`・`duplicates` を含む）
- `GET /api/months` — 月ごとの件数・写真総数・編集写真件数
- `GET /api/zip?prefix=<photo/ からの相対フォルダ>&name=<zip名>` — フォルダを zip 圧縮してダウンロード
- `GET /api/download-resized?src=<photo/editphoto の元画像URL>&mode=long&size=1024` — mode（long=長辺／width=横／height=縦）と size（2048／1024／800／320）で縮小（縦横比維持・拡大なし）。旧 `max=<px>` も長辺指定として可
- `GET /api/shrink-config` / `POST /api/shrink-config` — 縮小設定の取得・保存（JSON `{"mode": "long", "size": 1024}`）
- `POST /api/delete` — 写真を削除（JSON `{"paths": [...]}`。ファイル実体・サムネイル・DB 行。`edit/` prefix で編集フォルダ内も可）
- `GET /api/edits` — 編集画像フォルダの一覧
- `POST /api/edit-save` — 編集結果を編集フォルダに保存（multipart）
- `POST /api/edit-overwrite` — 編集結果で上書き保存（multipart `path` + ファイル）
- `POST /api/rename` — ファイル名を変更（JSON `{"path", "name"}`。拡張子は維持、DB・サムネイルも追従）
- `POST /api/rotate` — 元画像を90度回転して上書き保存（JSON `{"path", "dir": "left"|"right"}`。EXIF維持、サムネイル・DBも更新。動画は対象外）
- `GET /api/blur-service?name=faceblur|bgblur` — ぼかしサービス（faceblur / bgblur）を編集画面から iframe で使える状態を返す（`installed` / `running` / 導入ステータス）
- `POST /api/blur-install` — ぼかしサービスを同じコンテナに導入（JSON `{"name": "faceblur"|"bgblur"}`。git clone + scripts/install.sh をバックグラウンドで実行）
- `GET /api/blur-install-status?name=...` — 導入の進行状況（`state: idle/running/done/error` とログ）
- `GET|POST /blur/{svc}/...` — ぼかしサービスへのプロキシ（127.0.0.1 のみ待ち受けのため。HTML 内の `/static/` 参照は `/blur/{svc}/static/` に書き換え）
- `GET /api/backup-config` — バックアップ設定を取得（パスワードはマスク）
- `POST /api/backup-config` — バックアップ設定を保存
- `POST /api/backup-run` — バックアップを今すぐ実行（バックグラウンド。ターゲットが無ければ自動作成）
- `POST /api/backup-ssh-test` — SSH接続だけ確認（接続エラー切り分け用）
- `POST /api/backup-sshpass-install` — `sshpass` をサーバー側に自動導入（未導入時の確認用。`{"skipUpdate": true}` で apt update を省略して再試行可）
- `POST /api/backup-ssh-hostkey-fix` — ホスト鍵変更時の古い鍵削除＋新規登録（指紋の確認表示で承諾後のみ。`{"ssh": {...}}`）
- `POST /api/backup-target-check` — ターゲットフォルダ確認。無ければ作成（`mkdir -p`）
- `GET /api/backup-status` — バックアップの状態・前回結果
- `POST /api/backup-watch` — 監視の開始・停止（JSON `{"enabled": true}`）
- `POST /api/import` — サーバ上のフォルダから取り込む（JSON `{"src": "/media/usb/DCIM"}`。バックグラウンド実行）
- `GET /api/import-status` — 取り込みの状態・前回結果
- `POST /api/scan` — 既存の selfphoto-data から取り込む（バックグラウンド実行）
- `GET /api/scan-status` — scan の状態・前回結果
- `GET /api/sync/config` — 同期設定・状態（役割・相手・時刻・最終同期・結果・実行中）
- `POST /api/sync/config` — 同期設定を保存（JSON `{"role", "peer", "peer_name", "sync_time"}`。相手側も反対の役割に設定）
- `GET /api/sync/peers` — tailnet 内の同期相手候補（`tailscale status` から取得）
- `GET /api/sync/manifest` — 同期元の DB 一覧（`photos` / `edits` / `exported_at`）
- `POST /api/sync/files` — 同期元がファイルのチャンクを返す（JSON `{"chunks": [{"rel", "offset", "length"}]}`）
- `POST /api/sync/run` — 今すぐ同期（同期先は pull、同期元は相手に pull を指示）
- `POST /api/sync/trigger` — 同期元からの指示で pull をバックグラウンド実行
- `POST /api/sync/done` — 同期先から結果を通知し、同期元の表示を更新
- `POST /api/sync/stop` — 同期を停止（相手側の指定も解除）
- `POST /api/sync/unlink` — 相手側で停止されたときに相手指定を解除
- `POST /api/sync/role` — 相手側から役割・同期時刻を受け取る
- `POST /api/restart` — selfphoto-server.service を再起動（systemd 環境のみ）
- `POST /api/update` — GitHub から最新版を取得して更新（systemd 環境では続けて再起動）
- `GET /thumb/<相対パス>_thumb.webp` — サムネイル
- `GET /view/<相対パス>_view.webp` — ビューア用プレビュー（長辺1280pxのWebP）
- `GET /photo/<相対パス>` — オリジナル（Range 対応、動画シーク可）
- `GET /healthz` — ヘルスチェック

## アンインストール

写真データ (`/opt/lxd-data/selfphoto-data/photo`) は削除しない（`--purge` で削除）:

```bash
sudo ./uninstall.sh
```

### 手動で行う場合

```bash
# 1. サービス停止・無効化
sudo systemctl disable --now selfphoto-server.service
sudo systemctl disable --now selfphoto-scan.timer selfphoto-thumbs.timer

# 2. ユニットファイル削除
sudo rm /etc/systemd/system/selfphoto-*.service /etc/systemd/system/selfphoto-*.timer
sudo systemctl daemon-reload
sudo systemctl reset-failed 'selfphoto-*' 2>/dev/null || true

# 3. プログラム削除（写真データ /opt/lxd-data/selfphoto-data/photo/ は残る）
sudo rm -rf /opt/selfphoto/program /opt/selfphoto/README.md /opt/selfphoto/LICENSE /opt/selfphoto/uninstall.sh

# 4. データごと完全に削除する場合
sudo rm -rf /opt/selfphoto
sudo rm -rf /opt/lxd-data/selfphoto-data
```

## ライセンス

MIT License — 詳細は [LICENSE](LICENSE) を参照。
