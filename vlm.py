import io
import os
import queue
import signal
import threading
import time
from datetime import datetime
from urllib.parse import quote

import cv2
import numpy as np
import requests
from dotenv import load_dotenv
from google import genai
from PIL import Image
from picamera2 import Picamera2

# =========================================================
# タイムアウト用ヘルパー (カメラキャプチャ等のフリーズ防止)
# =========================================================


class TimeoutException(Exception):
    pass


def timeout_handler(signum, frame):
    raise TimeoutException("処理がタイムアウトしました")


class timeout:
    """SIGALRM を使用したタイムアウトコンテキストマネージャ (メインスレッド / Linux 環境用)"""

    def __init__(self, seconds=10):
        self.seconds = seconds

    def __enter__(self):
        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(self.seconds)

    def __exit__(self, exc_type, value, traceback):
        signal.alarm(0)


# =========================================================
# 定数設定
# =========================================================

LOG_DIR = "logs"
LOG_FILE = os.path.join(LOG_DIR, "analog_prediction.log")
ERROR_LOG_FILE = os.path.join(LOG_DIR, "gemini_errors.log")
PROMPT_FILE = "prompt.txt"
INFERENCE_IMAGE_PATH = "boardgame.jpg"

# フォールバック用モデルリスト（優先順位順）
FALLBACK_MODELS = [
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
]

# タイムアウト時間設定 (秒)
HTTP_TIMEOUT = 10
NEXTCLOUD_TIMEOUT = 30
CAMERA_TIMEOUT = 10
GEMINI_TIMEOUT = 180  # 3分間のタイムアウト

# 撮影・判定設定
INTERVAL = 60
NEXTCLOUD_UPLOAD_INTERVAL = 600  # Nextcloud への画像送信間隔 (秒: 10分)
CHANGE_THRESHOLD = 200000
CONFIDENCE_THRESHOLD = 80
UPLOAD_QUEUE_MAXSIZE = 20
SAME_ID_PAUSE_COUNT = 2  # 0以外の同じ推定IDが連続したときに推定を一時停止する回数
SAME_ID_PAUSE_SECONDS = 3600  # 同一ID連続時の推定停止時間 (秒: 1時間)

GAME_MAP = {"0": "何もしてない"}


# =========================================================
# 初期設定・環境変数
# =========================================================


def load_config():
    """環境変数を読み込み、必須項目の設定を確認する"""
    load_dotenv()

    nextcloud_username = os.getenv("NEXTCLOUD_USERNAME") or ""
    config = {
        "host_api_url": os.getenv("API_URL"),
        "gemini_api_key": os.getenv("GEMINI_API_KEY"),
        "analog_events_api_url": os.getenv("ANALOG_EVENTS_API_URL"),
        "nextcloud_url": (os.getenv("NEXTCLOUD_URL") or "").rstrip("/"),
        "nextcloud_username": nextcloud_username,
        "nextcloud_user_id": os.getenv("NEXTCLOUD_USER_ID") or nextcloud_username,
        "nextcloud_app_password": os.getenv("NEXTCLOUD_APP_PASSWORD") or "",
        "nextcloud_upload_dir": (os.getenv("NEXTCLOUD_UPLOAD_DIR") or "").strip("/"),
    }

    required_keys = [
        ("API_URL", config["host_api_url"]),
        ("GEMINI_API_KEY", config["gemini_api_key"]),
        ("ANALOG_EVENTS_API_URL", config["analog_events_api_url"]),
        ("NEXTCLOUD_URL", config["nextcloud_url"]),
        ("NEXTCLOUD_USERNAME", config["nextcloud_username"]),
        ("NEXTCLOUD_APP_PASSWORD", config["nextcloud_app_password"]),
    ]
    for env_name, value in required_keys:
        if not value:
            raise ValueError(f"{env_name} が設定されていません")

    return config


# =========================================================
# ログ出力関数
# =========================================================


def write_error_log(error_type, model_name, detail=""):
    """429 / 503 エラー発生時に日時・エラー種別・モデル名をログファイルへ追記"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_line = f"[{timestamp}] ERROR: {error_type} | MODEL: {model_name}"
    if detail:
        log_line += f" | DETAIL: {detail}"
    log_line += "\n"

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(ERROR_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(log_line)
    except Exception as e:
        print("❌ エラーログ保存失敗:", e)


def write_prediction_log(result, analog_id, confidence, reason):
    """推定結果をログファイルへ追記"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write("========================================\n")
            f.write(f"日時: {timestamp}\nid: {analog_id}\n信頼度: {confidence}%\n根拠: {reason}\n")
            f.write("Gemini生回答:\n" + (result.strip() if result else "なし") + "\n")
            f.write("========================================\n\n")
    except Exception as e:
        print("ログ保存エラー:", e)


# =========================================================
# ゲーム一覧 & Prompt
# =========================================================


def get_game_map(session, analog_events_api_url):
    """ホストAPIからアナログゲーム一覧を取得して GAME_MAP を更新する"""
    global GAME_MAP
    try:
        print("🎲 ゲーム一覧を取得しています...")
        response = session.get(
            analog_events_api_url,
            params={"game_type": "analog"},
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()

        games = response.json()["data"]
        new_game_map = {"0": "何もしてない"}
        for game in games:
            new_game_map[str(game["ID"])] = game["Name"]

        GAME_MAP = new_game_map
        print("✅ ゲーム一覧取得完了")
    except Exception as e:
        print("❌ ゲーム一覧取得エラー:", e)


def create_prompt():
    """prompt.txt を読み込み、ゲーム候補一覧を埋め込んだプロンプトを生成する"""
    if not os.path.exists(PROMPT_FILE):
        raise FileNotFoundError(f"{PROMPT_FILE} が見つかりません")

    with open(PROMPT_FILE, "r", encoding="utf-8") as f:
        prompt_template = f.read()
    candidates = "\n".join(f'    "{gid}": "{gname}",' for gid, gname in GAME_MAP.items())
    return prompt_template.replace("{GAME_CANDIDATES}", candidates)


# =========================================================
# カメラ & 画像処理
# =========================================================


def init_camera():
    """Picamera2 を初期化して起動する"""
    picam2 = Picamera2()
    camera_config = picam2.create_preview_configuration(
        main={"size": (640, 640), "format": "RGB888"}
    )
    picam2.configure(camera_config)
    picam2.start()
    time.sleep(2)
    print("📷 Camera started")
    return picam2


def safe_capture_array(picam2):
    """タイムアウト保護付きでカメラから画像を取得し、RGB配列へ変換する"""
    with timeout(CAMERA_TIMEOUT):
        frame = picam2.capture_array()
        # チャンネル軸 (B, G, R) を反転させて (R, G, B) にスワップ
        return frame[:, :, ::-1]


def frame_to_jpeg_bytes(frame):
    """RGB配列を JPEG バイト列にエンコードする"""
    buffer = io.BytesIO()
    Image.fromarray(frame).save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def has_changed(prev_frame, current_frame, threshold=CHANGE_THRESHOLD):
    """2フレーム間の画素差分から変化の有無を判定する"""
    prev_gray = cv2.cvtColor(prev_frame, cv2.COLOR_RGB2GRAY)
    curr_gray = cv2.cvtColor(current_frame, cv2.COLOR_RGB2GRAY)
    diff = cv2.absdiff(prev_gray, curr_gray)
    _, diff = cv2.threshold(diff, 30, 255, cv2.THRESH_BINARY)

    changed_pixels = np.count_nonzero(diff)
    total_pixels = diff.size
    percentage = (changed_pixels / total_pixels) * 100

    print(f"📊 画面変化: {changed_pixels:,} / {total_pixels:,} px ({percentage:.2f}%) - 閾値: {threshold:,} px")
    return changed_pixels > threshold


# =========================================================
# Nextcloud WebDAV 送信
# =========================================================


def build_nextcloud_base_url(config):
    """Nextcloud WebDAV のユーザーファイルルート URL を生成する"""
    encoded_user = quote(config["nextcloud_user_id"], safe="")
    return f"{config['nextcloud_url']}/remote.php/dav/files/{encoded_user}"


def build_nextcloud_dir_url(config):
    """Nextcloud 上のアップロード先ディレクトリ URL を生成する"""
    base_url = build_nextcloud_base_url(config)
    upload_dir = config["nextcloud_upload_dir"]
    if not upload_dir:
        return base_url

    encoded_parts = [quote(part, safe="") for part in upload_dir.split("/") if part]
    if not encoded_parts:
        return base_url
    return f"{base_url}/{'/'.join(encoded_parts)}"


def ensure_nextcloud_dir(nc_session, config):
    """Nextcloud 上のアップロード先ディレクトリが存在しない場合に MKCOL で作成する"""
    upload_dir = config["nextcloud_upload_dir"]
    if not upload_dir:
        return True

    auth = (config["nextcloud_username"], config["nextcloud_app_password"])
    current_url = build_nextcloud_base_url(config)
    parts = [part for part in upload_dir.split("/") if part]

    for part in parts:
        current_url = f"{current_url}/{quote(part, safe='')}"
        res = nc_session.request("MKCOL", current_url, auth=auth, timeout=NEXTCLOUD_TIMEOUT)
        # 201: 新規作成, 405: 既に存在
        if res.status_code not in (200, 201, 204, 405):
            res.raise_for_status()
    return True


def upload_to_nextcloud(nc_session, config, filename, jpeg_bytes, dir_ready):
    """WebDAV PUT を用いて Nextcloud に画像ファイルを送信する"""
    auth = (config["nextcloud_username"], config["nextcloud_app_password"])
    if not dir_ready:
        ensure_nextcloud_dir(nc_session, config)
        dir_ready = True

    dir_url = build_nextcloud_dir_url(config)
    file_url = f"{dir_url}/{quote(filename, safe='')}"
    headers = {"Content-Type": "image/jpeg"}

    res = nc_session.put(
        file_url,
        data=jpeg_bytes,
        headers=headers,
        auth=auth,
        timeout=NEXTCLOUD_TIMEOUT,
    )
    if res.status_code in (404, 409):
        ensure_nextcloud_dir(nc_session, config)
        res = nc_session.put(
            file_url,
            data=jpeg_bytes,
            headers=headers,
            auth=auth,
            timeout=NEXTCLOUD_TIMEOUT,
        )

    res.raise_for_status()
    print(f"☁️ Nextcloud 送信完了: {filename} (HTTP Status: {res.status_code})")
    return dir_ready


def nextcloud_upload_worker(upload_queue, config, stop_event):
    """撮影された画像を継続的に Nextcloud へ送信するワーカースレッド"""
    nc_session = requests.Session()
    dir_ready = False

    while not stop_event.is_set() or not upload_queue.empty():
        try:
            filename, jpeg_bytes = upload_queue.get(timeout=1.0)
        except queue.Empty:
            continue

        try:
            dir_ready = upload_to_nextcloud(nc_session, config, filename, jpeg_bytes, dir_ready)
        except Exception as e:
            dir_ready = False
            print(f"❌ Nextcloud 送信失敗 ({filename}): {e}")
        finally:
            upload_queue.task_done()

    nc_session.close()


# =========================================================
# Gemini 推論・結果解析・ホストサーバー通知
# =========================================================


def call_gemini_with_timeout(client, model_name, image, prompt, timeout_seconds=GEMINI_TIMEOUT):
    """ワーカースレッドでも安全にタイムアウト制御できるよう Thread + Queue で Gemini API を呼び出す"""
    result_queue = queue.Queue(maxsize=1)

    def _run():
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[image, prompt],
            )
            result_queue.put(("ok", response))
        except Exception as exc:
            result_queue.put(("err", exc))

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()

    try:
        status, payload = result_queue.get(timeout=timeout_seconds)
    except queue.Empty:
        raise TimeoutException(f"Gemini API が {timeout_seconds} 秒でタイムアウトしました")

    if status == "err":
        raise payload
    return payload


def recognize_boardgame(client, image_path, prompt, stop_event):
    """
    Gemini API を呼び出し、タイムアウト保護およびエラー時のログ出力を行いつつモデル変更・再試行する
    """
    with Image.open(image_path) as opened_image:
        image = opened_image.copy()

    while not stop_event.is_set():
        for model_name in FALLBACK_MODELS:
            if stop_event.is_set():
                return None

            try:
                print(f"🤖 Gemini 推論中 (モデル: {model_name})...")
                response = call_gemini_with_timeout(
                    client,
                    model_name,
                    image,
                    prompt,
                    timeout_seconds=GEMINI_TIMEOUT,
                )

                if response.text:
                    print(f"✅ Gemini 応答受信 (モデル: {model_name})")
                    return response.text

                raise RuntimeError(f"Gemini({model_name})から応答本文がありません")

            except Exception as e:
                err_msg = str(e)
                print(f"❌ Geminiエラー ({model_name}): {err_msg}")

                if "429" in err_msg:
                    write_error_log("429 (Rate Limit Exceeded)", model_name, err_msg[:100])
                    print("⚠️ 429エラー(レート制限)が発生。1時間待機します...")
                    if stop_event.wait(3600):
                        return None
                    break

                if "503" in err_msg or "timeout" in err_msg.lower() or isinstance(e, TimeoutException):
                    err_type = (
                        "Timeout (3 mins)"
                        if isinstance(e, TimeoutException)
                        else ("503 (Service Unavailable)" if "503" in err_msg else "Timeout")
                    )
                    write_error_log(err_type, model_name, err_msg[:100])
                    print(f"🔄 {err_type} を検知。別のモデルに切り替えます...")
                    if stop_event.wait(2):
                        return None
                    continue

                write_error_log("Other Error", model_name, err_msg[:100])
                print("⚠️ 10分待機後に再試行します...")
                if stop_event.wait(600):
                    return None
                break
        else:
            print("⚠️ すべてのモデルで失敗しました。5分待機後に最初のモデルから再試行します...")
            if stop_event.wait(300):
                return None

    return None


def parse_result(result):
    """Gemini の応答テキストから id・信頼度・根拠を抽出する"""
    analog_id, confidence, reason = "0", 0, ""
    if not result:
        return analog_id, confidence, reason

    for line in result.splitlines():
        line = line.strip()
        if line.lower().startswith("id"):
            try:
                analog_id = line.split(":", 1)[1].strip()
            except Exception:
                pass
        elif "信頼度" in line:
            try:
                confidence = int(line.split(":", 1)[1].replace("%", "").strip())
            except Exception:
                pass
        elif "根拠" in line:
            try:
                reason = line.split(":", 1)[1].strip()
            except Exception:
                pass
    return analog_id, confidence, reason


def notify_server(http_session, host_api_url, analog_id=None, inference_running=None):
    """ホストサーバーへ推定状態および推定結果（JSON）のみを通知する"""
    data = {}
    if analog_id is not None:
        data["analog_id"] = str(analog_id)
    if inference_running is not None:
        data["inference_running"] = str(inference_running)

    try:
        res = http_session.post(host_api_url, json=data, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        print(f"📤 サーバー通知完了 (HTTP Status: {res.status_code})")
    except requests.exceptions.RequestException as e:
        print(f"❌ サーバーへの送信失敗: {e}")


# =========================================================
# キュー制御 & メイン/推論ループ
# =========================================================


def enqueue_upload(upload_queue, item):
    """Nextcloud 送信キューに画像を追加する（満杯時は最古を破棄して最新を残す）"""
    while True:
        try:
            upload_queue.put_nowait(item)
            return
        except queue.Full:
            try:
                dropped_name, _ = upload_queue.get_nowait()
                upload_queue.task_done()
                print(f"⚠️ Nextcloud 送信キューが満杯のため古い画像を破棄しました: {dropped_name}")
            except queue.Empty:
                pass


def put_latest_frame(inference_queue, frame):
    """推論スレッド向けの最新フレーム枠（サイズ1）を常に最新画像で更新する"""
    while True:
        try:
            inference_queue.put_nowait(frame)
            return
        except queue.Full:
            try:
                inference_queue.get_nowait()
            except queue.Empty:
                pass


def update_same_id_streak(analog_id, last_non_zero_id, consecutive_count):
    """0以外の同じ推定IDが連続した回数を更新して (last_id, count) を返す"""
    if not analog_id or analog_id == "0":
        return None, 0
    if analog_id == last_non_zero_id:
        return last_non_zero_id, consecutive_count + 1
    return analog_id, 1


def inference_worker(inference_queue, stop_event, client, config, prompt):
    """画像変化検出〜推定〜結果通知を独立して実行するワーカースレッド"""
    http_session = requests.Session()
    previous_frame = None
    last_non_zero_id = None
    consecutive_same_id = 0

    while not stop_event.is_set():
        try:
            current_frame = inference_queue.get(timeout=1.0)
        except queue.Empty:
            continue

        if previous_frame is None:
            previous_frame = current_frame
            print("🟢 初回フレーム取得完了・監視開始")
            continue

        try:
            # 4. 画像変化検出
            if not has_changed(previous_frame, current_frame):
                previous_frame = current_frame
                continue

            # 5. 推定開始通知
            start_time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"🚀 推定を開始します (時刻: {start_time_str})")
            notify_server(http_session, config["host_api_url"], inference_running=True)

            # 6. Gemini によるゲーム推定
            Image.fromarray(current_frame).save(INFERENCE_IMAGE_PATH)
            result = recognize_boardgame(client, INFERENCE_IMAGE_PATH, prompt, stop_event)
            if result is None:
                notify_server(http_session, config["host_api_url"], inference_running=False)
                break

            # 7. 推定結果の解析
            analog_id, confidence, reason = parse_result(result)
            if confidence < CONFIDENCE_THRESHOLD:
                analog_id = "0"

            # 8. 推定結果の記録
            print(f"🎮 推定ID: {analog_id} (信頼度: {confidence}%)")
            write_prediction_log(result, analog_id, confidence, reason)

            # 9. ホストサーバーへの推定結果送信（画像は送らない）
            notify_server(
                http_session,
                config["host_api_url"],
                analog_id=analog_id,
                inference_running=False,
            )

            # 10. 監視の再開（0以外の同じIDが規定回数続いたら推定のみ一時停止）
            previous_frame = current_frame
            last_non_zero_id, consecutive_same_id = update_same_id_streak(
                analog_id, last_non_zero_id, consecutive_same_id
            )
            if consecutive_same_id >= SAME_ID_PAUSE_COUNT:
                print(
                    f"⏸️ 0以外の同じ推定ID ({analog_id}) が {consecutive_same_id} 回連続したため、"
                    f"推定を {SAME_ID_PAUSE_SECONDS // 60} 分間停止します（画像取得・Nextcloud送信は継続）"
                )
                last_non_zero_id = None
                consecutive_same_id = 0
                if stop_event.wait(SAME_ID_PAUSE_SECONDS):
                    break
                print("▶️ 推定の一時停止が終了しました。監視を再開します")

        except Exception as e:
            print("推定処理エラー:", e)
            notify_server(http_session, config["host_api_url"], inference_running=False)

    http_session.close()


def capture_loop(picam2, upload_queue, inference_queue, stop_event):
    """メインスレッドで定周期（INTERVAL秒）の画像取得とキュー投入を継続する"""
    next_capture_time = time.monotonic()
    next_upload_time = next_capture_time

    while not stop_event.is_set():
        wait_seconds = next_capture_time - time.monotonic()
        if wait_seconds > 0 and stop_event.wait(wait_seconds):
            break

        capture_start = time.monotonic()
        try:
            # 2. 画像取得
            frame = safe_capture_array(picam2)

            # 3. Nextcloud への画像ファイル送信（NEXTCLOUD_UPLOAD_INTERVAL ごとにキュー投入）
            if next_capture_time >= next_upload_time:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"capture_{timestamp}.jpg"
                jpeg_bytes = frame_to_jpeg_bytes(frame)
                enqueue_upload(upload_queue, (filename, jpeg_bytes))
                while next_upload_time <= next_capture_time:
                    next_upload_time += NEXTCLOUD_UPLOAD_INTERVAL

            # 推論スレッドへ最新フレームを供給（毎回）
            put_latest_frame(inference_queue, frame)

        except TimeoutException as e:
            print(f"⚠️ カメラキャプチャがタイムアウトしました: {e}")
        except Exception as e:
            print(f"❌ 画像取得エラー: {e}")

        next_capture_time += INTERVAL
        if next_capture_time <= capture_start:
            next_capture_time = time.monotonic() + INTERVAL


# =========================================================
# エントリーポイント
# =========================================================


def main():
    # 1. 初期設定
    config = load_config()
    os.makedirs(LOG_DIR, exist_ok=True)

    init_session = requests.Session()
    try:
        get_game_map(init_session, config["analog_events_api_url"])
    finally:
        init_session.close()

    prompt = create_prompt()
    client = genai.Client(api_key=config["gemini_api_key"])
    picam2 = init_camera()

    stop_event = threading.Event()
    upload_queue = queue.Queue(maxsize=UPLOAD_QUEUE_MAXSIZE)
    inference_queue = queue.Queue(maxsize=1)

    upload_thread = threading.Thread(
        target=nextcloud_upload_worker,
        args=(upload_queue, config, stop_event),
        name="NextcloudUploadWorker",
        daemon=True,
    )
    infer_thread = threading.Thread(
        target=inference_worker,
        args=(inference_queue, stop_event, client, config, prompt),
        name="InferenceWorker",
        daemon=True,
    )

    upload_thread.start()
    infer_thread.start()

    try:
        capture_loop(picam2, upload_queue, inference_queue, stop_event)
    except KeyboardInterrupt:
        print("\n⏹️ 終了処理中...")
    finally:
        stop_event.set()
        upload_thread.join(timeout=5)
        infer_thread.join(timeout=5)
        picam2.stop()
        print("Camera stopped")


if __name__ == "__main__":
    main()
