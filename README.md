# lazy-gate

**Sablier（Docker向け Scale-to-Zero ツール）オマージュ**の、Windows ネイティブ環境向け **オンデマンド VRAM/RAM 節約ゲートウェイ ＆ GPU 調停プロキシ** です。

普段はわずか **約 10MB** のメモリで待機し、ポートへアクセスがあった瞬間だけ対象の AI サーバーを起動し、使われなくなると自動で停止・解放します。  
**とくに「ローカル LLM 推論エンジン」と「ComfyUI（画像・動画生成）」を 1 枚の GPU（VRAM 16GB〜24GB クラス）で併用する環境** に最適化されています。

---

## 特徴・なぜ作ったか

* **Sablier の体験を Windows ネイティブのローカル AI へ**
  Docker ではなく Windows 上で直接動く ComfyUI、Gradio WebUI、各種バッチ起動アプリをそのまま Scale-to-Zero 化できます。
* **推論エンジン × ComfyUI の自動 GPU 調停（Governor）**
  * **LLM 推論優先の切り替わり**: LLM 推論プロキシへリクエストが来ると、アイドル中の ComfyUI に `/free`（ソフト退避：モデルだけ VRAM から降ろしプロセスは維持）またはハード停止を実行し、即座に VRAM を明け渡します。
  * **画像生成（`POST /prompt`）時の安全退避**: ComfyUI への生成投入を検知すると、実行中の LLM 推論の完了＋静寂猶予を待ってから LLM を `/unload` し、OOM（メモリ不足）を防ぎつつスムーズに生成へ移行します。
  * **受動ポーリングによる誤起動防止**: ブラウザを開きっぱなしにした時の `/ws?` や `/queue`、`/system_stats` などの自動ポーリングではアイドルタイマーをリセットせず、スリープ中に勝手に再起動する「ゾンビ復活」も防ぎます。
* **学習・ゲームとの共存フック**
  * LoRA 学習（Fizgig 等）やフルスクリーンゲームを検知して、対話・生成需要がある間だけ学習を一時停止（`pause`）し、終了後に自動再開（`resume`）します。

---

## 動作の仕組み

```text
[ブラウザ / Hermes / APIクライアント]
        │
        ▼ (公開ポート: 8188, 7861, 18089 など)
┌─────────────────────────────────────────┐
│ lazy-gate (待機メモリ ~10MB)            │
│  ├─ Scale-to-Zero プロキシ (main.py)     │
│  └─ GPU 調停 Governor (:7860 /status)   │
└───────┬─────────────────────────┬───────┘
        ▼ (必要時のみ自動起動)      ▼ (VRAM競合時に自動退避)
  [ComfyUI :18188]          [推論エンジン :8089]
  [WebUI   :17861..]        [学習ツール等]
```

1. **待機**: `lazy-gate` が設定された公開ポート（例: `8188`, `7861`）でリッスンして待機します。
2. **オンデマンド起動**: ポートにアクセスがあると、裏側の `command`（バッチファイル等）を実行して対象アプリを起動し、ポートが開いたら通信を透過転送します（TCP / WebSocket 対応）。
3. **VRAM 調停**: Governor が外部推論エンジンや ComfyUI の利用状況を監視し、衝突しないよう自動で退避・解放を行います。
4. **自動解放**: 能動的な通信や生成キューが空になってから `idle_timeout`（秒）経過すると、`taskkill`（および `psutil` による孤立プロセス検知）で子プロセスごと確実に終了し、VRAM/RAM を解放します。

---

## セットアップと使い方

### 1. 必要な環境
* **OS**: Windows 10 / 11
* **Python**: 3.12 以上
* **依存パッケージ**:
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\pip install psutil
  ```

### 2. 設定ファイル（`config.json`）の作成
同封の `config.example.json` を `config.json` にコピーし、ご自身の環境に合わせてパスやポートを書き換えてください。

```powershell
Copy-Item config.example.json config.json
```

#### `services` の主な設定項目
| 項目 | 説明 | 例 |
| :--- | :--- | :--- |
| `name` | サービス識別名（`comfyui` は専用調停フックが有効） | `"comfyui"` |
| `listen_host` | 公開待受アドレス（ローカル専用なら `"127.0.0.1"`） | `"0.0.0.0"` |
| `listen_port` | クライアントがアクセスする公開ポート | `8188` |
| `target_host` | 実体サーバーのホスト | `"127.0.0.1"` |
| `target_port` | 実体サーバーが裏でリッスンするポート | `18188` |
| `command` | 起動コマンド（バッチファイル等のフルパス） | `"C:\\path\\to\\start.bat"` |
| `cwd` | 作業ディレクトリ | `"C:\\path\\to\\app"` |
| `idle_timeout` | アイドル状態が続いてから停止するまでの秒数 | `600`（10分） |
| `startup_timeout` | 起動完了を待機する最大秒数 | `180`（3分） |

### 3. 起動方法
* **バックグラウンド常駐（推奨・コンソール非表示）**:
  * `run_silent.vbs` または `pythonw.exe run_gate.pyw` を実行（Windows スタートアップに登録すると便利です）。
* **ログを画面で見ながら起動**:
  * `run_lazy_gate.bat` を実行。
* **死活監視ウォッチドッグ**:
  * `watchdog.py` を定期実行することで、万が一プロセスが落ちても自動復旧できます。

### 4. 管理 API（Governor）
`governor.admin_port`（デフォルト `7860`）で状態確認や手動調停を行えます：
* `GET http://127.0.0.1:7860/health` — ヘルスチェック
* `GET http://127.0.0.1:7860/status` — 各サービス・外部推論エンジン・VRAM 調停状態・直近判断ログの JSON 取得
* `POST http://127.0.0.1:7860/acquire` — 明示的な GPU 確保リクエスト（`{"service": "comfyui", "reason": "..."}`）
* `POST http://127.0.0.1:7860/release` — 確保したリースの解放

---

## ファイル構成
* `main.py` — Scale-to-Zero リバースプロキシ本体
* `governor.py` / `gate_core/` — 推論エンジン・ComfyUI・学習ツール間の GPU/VRAM 調停ロジックと管理 API
* `fizgig_hook.py` — バックグラウンド学習の pause / resume フック
* `run_gate.pyw` / `run_silent.vbs` / `run_lazy_gate.bat` — 起動ランチャー
* `watchdog.py` — プロセス監視スクリプト
* `tests/` — 単体テスト (`python -m unittest discover -s tests`)
