# File: web_app.py
import asyncio
import hashlib
import io
import os
import re
import threading
from collections import OrderedDict
from flask import Flask, render_template, request, jsonify, send_file
import edge_tts

from core.scraper import NovelScraper
from utils.storage import HistoryManager

app = Flask(__name__)

# ================= VÒNG LẶP ASYNCIO NỀN CỐ ĐỊNH + CACHE RAM CHO TTS =================
_TTS_LOOP = asyncio.new_event_loop()


def _start_background_loop(loop: asyncio.AbstractEventLoop) -> None:
    asyncio.set_event_loop(loop)
    loop.run_forever()


_TTS_THREAD = threading.Thread(target=_start_background_loop, args=(_TTS_LOOP,), daemon=True)
_TTS_THREAD.start()

# Lưu 80 đoạn âm thanh gần nhất trong RAM & chống tạo trùng 1 đoạn cùng lúc
TTS_CACHE: OrderedDict = OrderedDict()
TTS_CACHE_MAX = 80
TTS_INFLIGHT = {}
TTS_LOCK = threading.Lock()


def _speed_to_rate_str(speed: float) -> str:
    """Chuyển hệ số tốc độ (0.5 - 2.0) thành chuỗi phần trăm cho edge-tts."""
    percent = int(round((float(speed) - 1.0) * 100))
    return f"+{percent}%" if percent >= 0 else f"{percent}%"


class FastTextPolisher:
    """Bộ lọc sửa lỗi từ viết tắt & dấu phổ biến tức thì (< 1ms, giữ nguyên ngắt đoạn)."""

    QUICK_FIXES = [
        (r"\bnao\s+khi\b", "não khỉ"),
        (r"\bnão\s+khi\b", "não khỉ"),
        (r"\bnao\s+khỉ\b", "não khỉ"),
        (r"\b(con|lũ|bầy|đám|một\s+con)\s+khi\b", r"\1 khỉ"),
        (r"\bngoan\s+ngoản\b", "ngoan ngoãn"),
        (r"\blăn\s+tan\b", "lăn tăn"),
        (r"\bvô\s+cũng\b", "vô cùng"),
        (r"\b(như|vì|đúng|thế)\s+vây\b", r"\1 vậy"),
        (r"\bthán\s+khí\b(?=\s+(?:cổ\s+xưa|của\s+hắn|bị\s+đánh|vỡ\s+nát|phát\s+sáng))", "Thánh khí"),
        (r"\b(đánh\s+nứt(?:\s+cả)?|tế\s+ra|cổ|cấp)\s+thán\s+khí\b", r"\1 Thánh khí"),
        (r"\bko\b", "không"),
        (r"\bđc\b", "được"),
    ]

    @classmethod
    def polish(cls, text: str, custom_dict: dict = None) -> str:
        if not text:
            return ""

        paragraphs = re.split(r"\n+", text)
        polished_paras = []

        for para in paragraphs:
            result = para.strip()
            if not result:
                continue

            result = re.sub(r",\s*,+", ",", result)
            result = re.sub(r"\.\s*\.(?!\.)", ".", result)
            result = re.sub(r"([,;:!?])([^\s\d\"'”’)])", r"\1 \2", result)
            result = re.sub(r"[ \t]+([,.;:!?])", r"\1", result)

            for pattern, replacement in cls.QUICK_FIXES:
                result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)

            if custom_dict and isinstance(custom_dict, dict):
                for wrong_word, right_word in custom_dict.items():
                    w = str(wrong_word).strip()
                    r = str(right_word).strip()
                    if w and r:
                        pattern = rf"(?<!\w){re.escape(w)}(?!\w)"
                        result = re.sub(pattern, r, result, flags=re.IGNORECASE)

            result = re.sub(r"[ \t]+", " ", result).strip()
            if result:
                polished_paras.append(result)

        return "\n\n".join(polished_paras)


async def _synthesize_audio_bytes(text: str, voice: str, rate_str: str) -> bytes:
    """Chuyển văn bản thành âm thanh MP3 trên RAM, timeout ngắn và tự thử lại nhanh."""
    last_err = None
    for attempt in range(2):
        try:
            try:
                communicate = edge_tts.Communicate(
                    text=text,
                    voice=voice,
                    rate=rate_str,
                    connect_timeout=7,
                    receive_timeout=20,
                )
            except TypeError:
                communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate_str)

            audio_buffer = io.BytesIO()
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_buffer.write(chunk["data"])
            data = audio_buffer.getvalue()
            if len(data) > 100:
                return data
        except Exception as e:
            last_err = e
            await asyncio.sleep(0.35 * (attempt + 1))
    raise RuntimeError(f"Không thể tạo âm thanh TTS: {last_err}")


async def _synth_and_store(cache_key: str, text: str, voice: str, rate_str: str) -> bytes:
    try:
        data = await asyncio.wait_for(
            _synthesize_audio_bytes(text, voice, rate_str),
            timeout=28,
        )
        with TTS_LOCK:
            TTS_CACHE[cache_key] = data
            TTS_CACHE.move_to_end(cache_key)
            if len(TTS_CACHE) > TTS_CACHE_MAX:
                TTS_CACHE.popitem(last=False)
            TTS_INFLIGHT.pop(cache_key, None)
        return data
    except Exception:
        with TTS_LOCK:
            TTS_INFLIGHT.pop(cache_key, None)
        raise


def _start_or_get_tts(text: str, voice: str, rate_str: str):
    cache_key = hashlib.md5(f"{voice}|{rate_str}|{text}".encode("utf-8")).hexdigest()
    with TTS_LOCK:
        cached = TTS_CACHE.get(cache_key)
        if cached is not None:
            TTS_CACHE.move_to_end(cache_key)
            return cached, None

        fut = TTS_INFLIGHT.get(cache_key)
        if fut is None:
            fut = asyncio.run_coroutine_threadsafe(
                _synth_and_store(cache_key, text, voice, rate_str),
                _TTS_LOOP,
            )
            TTS_INFLIGHT[cache_key] = fut
        return None, fut


def _get_tts_bytes(text: str, voice: str, rate_str: str) -> bytes:
    cached, fut = _start_or_get_tts(text, voice, rate_str)
    if cached is not None:
        return cached
    return fut.result(timeout=30)


def _prewarm_chunks(chunks: list, voice: str, speed: float) -> None:
    """Tạo sẵn âm thanh 2 đoạn đầu ngay trên RAM Server khi chương vừa tải xong."""
    try:
        rate_str = _speed_to_rate_str(speed)
        for text in chunks[:2]:
            clean_t = (text or "").strip()
            if clean_t and re.search(r"[a-zA-Z0-9\u00C0-\u024F\u1E00-\u1EFF]", clean_t):
                _start_or_get_tts(clean_t, voice, rate_str)
    except Exception:
        pass


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/scrape", methods=["POST"])
def api_scrape():
    """API tải chương truyện (hỗ trợ Cookie đăng nhập), tạo sẵn âm thanh 2 đoạn đầu và lưu lịch sử."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    custom_dict = data.get("custom_dict") or {}
    cookie = (data.get("cookie") or "").strip()
    voice = data.get("voice") or "vi-VN-HoaiMyNeural"
    speed = float(data.get("speed") or 1.25)

    if not url:
        return jsonify({"error": "Vui lòng nhập đường dẫn (URL) của chương truyện!"}), 400

    try:
        title, raw_chunks, prev_url, next_url = NovelScraper.fetch_chapter(url, cookie=cookie)
        chunks = [FastTextPolisher.polish(c, custom_dict) for c in raw_chunks]
        chunks = [c for c in chunks if c]
        history = HistoryManager.add_entry(title, url, total_chunks=len(chunks))

        # Tạo sẵn âm thanh 2 đoạn đầu ngay trên nền Asyncio
        _prewarm_chunks(chunks, voice, speed)

        return jsonify({
            "title": title,
            "url": url,
            "chunks": chunks,
            "prev_url": prev_url,
            "next_url": next_url,
            "history": history,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/prefetch", methods=["POST"])
def api_prefetch():
    """Tải trước chương tiếp theo (và tạo sẵn đoạn âm thanh đầu tiên) vào RAM Cache."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    cookie = (data.get("cookie") or "").strip()
    custom_dict = data.get("custom_dict") or {}
    voice = data.get("voice") or "vi-VN-HoaiMyNeural"
    speed = float(data.get("speed") or 1.25)

    if not url:
        return jsonify({"status": "ignored"})

    def _bg_load():
        try:
            _, raw_chunks, _, _ = NovelScraper.fetch_chapter(url, timeout=7, cookie=cookie)
            chunks = [FastTextPolisher.polish(c, custom_dict) for c in raw_chunks[:1]]
            _prewarm_chunks(chunks, voice, speed)
        except Exception:
            pass

    threading.Thread(target=_bg_load, daemon=True).start()
    return jsonify({"status": "prefetching"})


@app.route("/api/parse-text", methods=["POST"])
def api_parse_text():
    """API nhận văn bản người dùng dán trực tiếp để đọc ngay."""
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    raw_text = (data.get("text") or "").strip()
    custom_dict = data.get("custom_dict") or {}
    voice = data.get("voice") or "vi-VN-HoaiMyNeural"
    speed = float(data.get("speed") or 1.25)

    if not raw_text:
        return jsonify({"error": "Vui lòng dán nội dung chương truyện vào ô!"}), 400

    try:
        clean_title, raw_chunks = NovelScraper.parse_raw_text(title, raw_text)
        chunks = [FastTextPolisher.polish(c, custom_dict) for c in raw_chunks]
        chunks = [c for c in chunks if c]
        _prewarm_chunks(chunks, voice, speed)
        return jsonify({
            "title": clean_title,
            "chunks": chunks,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tts", methods=["GET", "POST"])
def api_tts():
    """API tạo luồng âm thanh MP3 (hỗ trợ POST JSON cho đoạn dài, RAM Cache + gộp trùng lặp)."""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        text = (data.get("text") or "").strip()
        voice = data.get("voice") or "vi-VN-HoaiMyNeural"
        speed = float(data.get("speed") or 1.0)
    else:
        text = (request.args.get("text") or "").strip()
        voice = request.args.get("voice", "vi-VN-HoaiMyNeural")
        speed = float(request.args.get("speed", 1.0))

    if not text or not re.search(r"[a-zA-Z0-9\u00C0-\u024F\u1E00-\u1EFF]", text):
        return jsonify({"error": "Không có văn bản hợp lệ để đọc"}), 400

    rate_str = _speed_to_rate_str(speed)
    try:
        mp3_bytes = _get_tts_bytes(text, voice, rate_str)
        response = send_file(
            io.BytesIO(mp3_bytes),
            mimetype="audio/mpeg",
            as_attachment=False,
            download_name="chunk.mp3",
        )
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response
    except Exception as e:
        return jsonify({"error": f"Lỗi tạo giọng đọc TTS: {e}"}), 500


@app.route("/api/history", methods=["GET"])
def api_get_history():
    return jsonify(HistoryManager.load_history())


@app.route("/api/history/sync", methods=["POST"])
def api_sync_history():
    data = request.get_json(silent=True) or {}
    client_entries = data.get("history", [])
    merged = HistoryManager.sync_entries(client_entries)
    return jsonify(merged)


@app.route("/api/history/progress", methods=["POST"])
def api_update_progress():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    chunk_index = int(data.get("chunk_index") or 0)
    total_chunks = int(data.get("total_chunks") or 0)
    if not url:
        return jsonify({"error": "Missing url"}), 400
    updated = HistoryManager.update_progress(url, chunk_index, total_chunks)
    return jsonify(updated)


@app.route("/api/history/clear", methods=["POST"])
def api_clear_history():
    HistoryManager.clear_history()
    return jsonify({"status": "cleared"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
