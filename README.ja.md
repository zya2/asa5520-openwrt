# Cisco ASA 5520（非X）向け OpenWrt

Cisco ASA 5520で最新のOpenWrtを動かすためのビルドスクリプトです。
純正のROMMON／admin loaderの起動経路をそのまま使うので、ハードウェア
改造は不要で、いつでも純正ファームウェアに戻せます。

> **完成イメージは配布しません。** 起動イメージにはCisco純正の
> ローダーが含まれるため、このリポジトリにはビルドスクリプトだけを
> 置いています。自分の `asa917-32-k8.bin` を用意して、ローカルで
> 組み立ててください。組み立てたイメージの再配布はしないでください。

English: [README.md](README.md)

## 状況

- 実機ASA 5520（RAM 1GB、CF 256MB）で、CFからの起動、LuCI、
  再起動後も設定が残ることを確認済み（OpenWrt 23.05.6版）。
- 現在のビルドは **OpenWrt 25.12.7**（Linux 6.12.122、x86/generic
  32bit）＋PHP 8.4。QEMUテスト70項目すべて合格
  （`tests/qemu-test.py`）。この版の実機起動は執筆時点で未確認です。
- 確認済みはASA 5520（非X）のみ。他のASA 5500系
  （5510/5540/5550、4GE SSM等の拡張カード）は**未検証**です。
- 非公式プロジェクトです。自己責任でどうぞ。Cisco社・OpenWrt
  プロジェクトとは無関係です。

## 内容

- WANはGigabitEthernet0/0（DHCP）、LANはGigabitEthernet0/1〜0/3と
  Management0/0のブリッジで `192.168.1.1/24`（ポート対応はMAC順からの
  推測で、WAN/LANの分かれ方は実機確認済み。各ポートの完全な対応は
  未確定）。内部用インターフェース2つは未使用。
- LuCI（ポート80、日本語）、シリアルコンソール9600 8N1、
  hostname `asa5520`、NTP有効、Asia/Tokyo。
- **設定永続化**: CF（`/dev/sda1`、FAT）上にext4ループイメージ
  `openwrt-overlay-v3.img` を自動作成し、initramfsルートへ
  bindマウントします。設定・パスワード・追加パッケージが再起動後も
  残ります。CFが無い・イメージが壊れている場合は揮発モードで起動し、
  コンソールに明示します。CF上の既存ファイルには触りません。
  旧v2のoverlayからは設定だけ自動移行します（旧ファイルは残します）。
- **PHP 8.4 Webサーバー**: uhttpd＋php-cgi、ポート8080、
  ドキュメントルート `/www/blog`（永続化）。mbstring、gd、curl、
  PDO（SQLite/MySQL）、opcache、zip、xml/dom等入り。`intl` は容量の
  都合で除外（後から `apk` で追加可）。サンプル `index.php` は公開前に
  置き換えてください。

## ビルド

必要なもの: Linux x86-64ホスト（`curl`、zstd対応 `tar`、`make`、
`python3`、`gzip`、tzdata）と、自分の純正 **`asa917-32-k8.bin`**
（ASA 9.1(7)32。実機のCFからコピーする等）。純正に戻すためにも
控えを消さないでください。

```sh
./build.sh /path/to/asa917-32-k8.bin
# -> dist/owrt917-k8.bin
```

スクリプトはドナーのサイズ/MD5/SHA256を既知のイメージと照合し、
違う場合は停止します（`ALLOW_UNKNOWN_DONOR=1` で自己責任の上書き可）。
公式OpenWrt 25.12.7 ImageBuilderをダウンロードして公式
`sha256sums` と照合し、カーネル＋initrdをビルド、ASA形式へ再梱包、
純正ローダーが検証するcfgのMD5/SHA-512/チェックサムを再計算して、
完成イメージを再検証します（`VERIFY PASS`）。なおLuCIの
パッケージフィードは随時更新されるため、後日再ビルドすると新しい
LuCIが入り、イメージのハッシュは以前と変わります。これは正常です。

## インストール／起動

最初のテストは、CFを書き換えないROMMONのTFTP直接起動が安全です。

1. シリアル9600 8N1、フロー制御なし。ASAから届くTFTPサーバーに
   `owrt917-k8.bin` を置く（例: Management0/0に直結したPC
   `192.168.1.2/24`）。
2. 電源投入直後にEscでROMMONへ入り、次を設定（変数名は世代で
   異なる場合あり。`?` でヘルプ確認）:

   ```
   ADDRESS=192.168.1.1
   SERVER=192.168.1.2
   GATEWAY=192.168.1.2
   IMAGE=owrt917-k8.bin
   PORT=Management0/0
   set
   tftp
   ```

恒常利用は、CF（`disk0:`）へ置いて起動指定する方法です。

```
copy tftp://192.168.1.2/owrt917-k8.bin disk0:/owrt917-k8.bin
configure terminal
boot system disk0:/owrt917-k8.bin
exit
write memory
reload
```

CFリーダーで、現在起動しているファイル名のまま上書きしても構いません。

初回起動でCF上にoverlayイメージが自動作成されます（少し時間が
かかります）。LAN側ポートから `http://192.168.1.1/`（LuCI）を開き、
**rootパスワードを設定**してください（初期状態では未設定）。
PHPサンプルは `http://192.168.1.1:8080/` です。サイトの置き方は
例: `scp -O -r ./site/* root@192.168.1.1:/www/blog/`

純正へ戻すには `boot system disk0:/asa917-32-k8.bin` に戻すか、
CFへ純正ファイルを戻して再起動。OpenWrtの初期化はCF上の
`openwrt-overlay-v3.img` 削除で行います。

パスワード設定とポート対応の確認が済むまで、WAN側を信用できない
ネットワークへつながないでください。対応が違うとLANが外側に出る
可能性があります。

## 制限

- カーネル＋initrdは純正スロット（27,219,088バイト）以内。ビルド時に
  チェックします。
- `sysupgrade` 非対応。更新は新しいイメージを作ってCFのファイルを
  差し替える形です。
- Cavium Nitrox暗号アクセラレータは未対応（オープンソースの
  ドライバーもレジスタ仕様書も存在しません）。
- ファン／LED／温度制御は未実装。
- `/` 直下、`/mnt`、`/var` は永続化されません。`/etc` 配下の設定は
  永続化されます（bindマウント方式の仕様）。

## 仕組み

起動経路（ROMMON → admin loader → pix → stubldr → bzImage）、
イメージレイアウト、cfgチェックサム方式は
[docs/boot-process.md](docs/boot-process.md)（英語）にまとめています。

## 構成

- `build.sh` — 全体ビルド（ドナー確認 → OpenWrt → 再梱包 → 検証）
- `openwrt-build/build.sh` — ImageBuilder実行とパッケージ選択
- `openwrt-build/files/` — rootfsオーバーレイ（ポート設定、永続化
  preinit、PHP/uhttpd設定、サンプルページ）
- `tools/analyze.py` — ASAイメージ解析とcfg検証
- `tools/repack.py` — ASAイメージの分割／結合／再構築
- `tests/qemu-test.py` — QEMU検証
  （`ASA_FINAL_BIN=dist/owrt917-k8.bin python3 tests/qemu-test.py`、
  `qemu-system-i386`、`mtools`、`debugfs` が必要）

## ライセンス

このリポジトリのスクリプトと設定はMITライセンスです
（[LICENSE](LICENSE)）。対象は自作コードのみで、Ciscoの
ファームウェア／ローダー（含まれていません）やOpenWrt本体
（GPL-2.0等。ImageBuilderはビルド時にOpenWrtプロジェクトから
ダウンロード）には及びません。

Cisco、ASAはCisco Systems, Inc.の商標、OpenWrtはOpenWrt
プロジェクトの商標です。本プロジェクトは非公式の相互運用目的の
ものです。
