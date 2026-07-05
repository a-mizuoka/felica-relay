# FelicaRelay

2台の PaSoRi を使って、実カードとリーダー/ライターの間で FeliCa のやり取りを
中継するツールです。片方の PaSoRi で実カードを読み取り、もう片方でそのカードを
エミュレートしてターゲットのリーダーに提示し、間で全てのコマンド/レスポンスを
中継(必要に応じて書き換え)します。

```
Card <-> [ R/W <-> relay <-> Emulator ] <-> Reader/Writer
```

ベース: [matrizea/FelicaRelay](https://github.com/matrizea/FelicaRelay)
(原作者 OLIET2357)。Unlicense によりパブリックドメインで公開されています。
本フォークではカード読み取り側の **RC-S300 対応**を追加しています。

## 必要なもの

- **RC-S380 を2台**、または **RC-S380 1台(エミュレータ側)+ RC-S300 1台
  (カード読み取り側)** — 後述の[RC-S300 を使う](#カード側に-rc-s300-を使う)を参照
- Python 3.6 以上(f-string のため)
- [nfcpy](https://github.com/nfcpy/nfcpy)
- [libusb1](https://pypi.org/project/libusb1/)(`usb1`)

```
pip install nfcpy libusb1
```

## セットアップ(Windows)

nfcpy および本ツールは PaSoRi と libusb 経由で通信するため、デバイスを
**WinUSB** ドライバに割り当てる必要があります。[Zadig](https://zadig.akeo.ie/)
を使用します。

- **RC-S380** — ドライバを WinUSB に置き換える(VID `054C`、PID `06C1`/`06C3`)。

## 使い方

両方のリーダーを接続し、どちらかにカードを載せて実行します。

```
python relay.py
```

カードが載っている側がカード読み取り側、もう片方がエミュレータになります。

### 連続動作モード

デフォルトでは1回のリーダーセッションで終了します。`-c`
(`--continue-emulation`)を付けると、カードの再読み取りと再エミュレーションを
繰り返すので、ターゲットのリーダーに何度でもかざせます。

```
python relay.py -c
```

## カード側に RC-S300 を使う

nfcpy は RC-S300 に**非対応**です(RC-S380 の `port100` プロトコルではなく、
CCID/APDU ベースのプロトコルを使うため)。そこで `rcs300.py` が libusb 経由で
RC-S300 を直接制御します。

RC-S300 を使えるのは**カード読み取り側のみ**です。**エミュレータ側は RC-S380 の
まま**にする必要があります(RC-S300 はカードエミュレーションができないため)。

### RC-S300 の Zadig 設定

RC-S300 は2つのインターフェースを持つ複合デバイスです。

| インターフェース | クラス | 用途 |
|---|---|---|
| Interface 0 | `0B`(CCID / スマートカード) | 標準 PC/SC — **触らない** |
| **Interface 1** | `FF`(ベンダー固有) | **本ツールが使う生プロトコル** |

Zadig で **Options → List All Devices** を有効にし、
**`SONY RC-S300`(Interface 1)**(VID `054C`、PID `0DC8`/`0DC9`)を選択して、
**その Interface だけ** に **WinUSB** をインストールします。Interface 0 は
触らない(PC/SC はそのまま使えます)、RC-S380 も触らないでください。

> 元に戻すには、デバイスマネージャーからその Interface の WinUSB ドライバを
> 削除します。

### 実行

RC-S300 にカードを載せて実行します。

```
python relay.py --card-rcs300 -c
```

RC-S300 は USB の VID/PID で自動検出されます。エミュレータ側の RC-S380 が
自動検出されない場合は、明示的に指定してください。

```
python relay.py --card-rcs300 -c --device-reader usb:001:005
```

## 書き換え(Replace）

中継中にやり取りを書き換えられます。

暗号化されていない10進データ `1000` を `12345` に書き換える(2バイト
リトルエンディアン):

```
python relay.py -d 1000 12345
```

16進での同じ指定:

```
python relay.py -r e803 3930
```

文字列の置換:

```
python relay.py -e ABC XYZ
```

## Tips

- 交換タイムアウトのデフォルトは `1s` です。長めのタイムアウトは交換を安定させ
  ます。FelicaReplay 互換のタイミングが必要な場合は `-t`(例:`-t 0.005`)で
  短くします。
- リーダーによってはシステムコード(`-s`)の指定が必要です。
- `--ignore-polling` が効く場合があります。
- `--block-write-response` はトランザクションを不整合にします。取り扱い注意。

## RC-S300 のトラブルシューティング

- `Cannot claim the RC-S300 interface (LIBUSB_ERROR_ACCESS)` — Interface 1 が
  まだ WinUSB になっていません。上記のとおり Zadig を実行してください。
- `No Card` — RC-S300 に FeliCa カードが載っているか確認してください(起動時に
  短いリトライ時間をとってポーリングします)。
