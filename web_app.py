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

# Cache RAM gọn nhẹ lưu 40 đoạn âm thanh TTS gần nhất (~1-2MB RAM)
TTS_CACHE: OrderedDict = OrderedDict()
TTS_CACHE_MAX = 40
TTS_CACHE_LOCK = threading.Lock()


def _speed_to_rate_str(speed: float) -> str:
    """Chuyển hệ số tốc độ (0.5 - 2.0) thành chuỗi phần trăm cho edge-tts."""
    percent = int(round((float(speed) - 1.0) * 100))
    return f"+{percent}%" if percent >= 0 else f"{percent}%"


class FastTextPolisher:
    """Bộ lọc sửa lỗi từ viết tắt & dấu phổ biến tức thì (< 1ms, không gọi AI)."""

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

        result = text
        result = re.sub(r",\s*,+", ",", result)
        result = re.sub(r"\.\s*\.(?!\.)", ".", result)
        result = re.sub(r"([,;:!?])([^\s\d\"'”’)])", r"\1 \2", result)
        result = re.sub(r"\s+([,.;:!?])", r"\1", result)

        for pattern, replacement in cls.QUICK_FIXES:
            result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)

        if custom_dict and isinstance(custom_dict, dict):
            for wrong_word, right_word in custom_dict.items():
                w = str(wrong_word).strip()
                r = str(right_word).strip()
                if w and r:
                    pattern = rf"(?<!\w){re.escape(w)}(?!\w)"
                    result = re.sub(pattern, r, result, flags=re.IGNORECASE)

        return re.sub(r"\s+", " ", result).strip()


async def _synthesize_audio_bytes(text: str, voice: str, rate_str: str) -> bytes:
    """Chuyển văn bản thành âm thanh MP3 trực tiếp trên RAM."""
    last_err = None
    for _ in range(2):
        try:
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
            await asyncio.sleep(0.25)
    raise RuntimeError(f"Không thể tạo âm thanh TTS: {last_err}")


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/scrape", methods=["POST"])
def api_scrape():
    """API tải chương truyện (hỗ trợ Cookie đăng nhập) và lưu lịch sử."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    custom_dict = data.get("custom_dict") or {}
    cookie = (data.get("cookie") or "").strip()

    if not url:
        return jsonify({"error": "Vui lòng nhập đường dẫn (URL) của chương truyện!"}), 400

    try:
        title, raw_chunks, prev_url, next_url = NovelScraper.fetch_chapter(url, cookie=cookie)
        chunks = [FastTextPolisher.polish(c, custom_dict) for c in raw_chunks]
        history = HistoryManager.add_entry(title, url, total_chunks=len(chunks))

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
    """Tải trước chương tiếp theo ở chế độ nền vào RAM Cache."""
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    cookie = (data.get("cookie") or "").strip()

    if not url:
        return jsonify({"status": "ignored"})

    def _bg_load():
        try:
            NovelScraper.fetch_chapter(url, timeout=7, cookie=cookie)
        except Exception:
            pass

    threading.Thread(target=_bg_load, daemon=True).start()
    return jsonify({"status": "prefetching"})


@app.route("/api/parse-text", methods=["POST"])
def api_parse_text():
    """API nhận văn bản người dùng dán trực tiếp để đọc ngay (cho web cần đăng nhập)."""
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()
    raw_text = (data.get("text") or "").strip()
    custom_dict = data.get("custom_dict") or {}

    if not raw_text:
        return jsonify({"error": "Vui lòng dán nội dung chương truyện vào ô!"}), 400

    try:
        clean_title, raw_chunks = NovelScraper.parse_raw_text(title, raw_text)
        chunks = [FastTextPolisher.polish(c, custom_dict) for c in raw_chunks]
        return jsonify({
            "title": clean_title,
            "chunks": chunks,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tts", methods=["GET"])
def api_tts():
    """API tạo luồng âm thanh MP3 (có RAM Cache tránh tạo lại các câu vừa đọc)."""
    text = (request.args.get("text") or "").strip()
    voice = request.args.get("voice", "vi-VN-HoaiMyNeural")
    speed = float(request.args.get("speed", 1.0))

    if not text:
        return jsonify({"error": "Không có văn bản để đọc"}), 400

    rate_str = _speed_to_rate_str(speed)
    cache_key = hashlib.md5(f"{voice}|{rate_str}|{text}".encode("utf-8")).hexdigest()

    with TTS_CACHE_LOCK:
        cached_bytes = TTS_CACHE.get(cache_key)
        if cached_bytes is not None:
            TTS_CACHE.move_to_end(cache_key)

    if cached_bytes is None:
        try:
            cached_bytes = asyncio.run(_synthesize_audio_bytes(text, voice, rate_str))
            with TTS_CACHE_LOCK:
                TTS_CACHE[cache_key] = cached_bytes
                if len(TTS_CACHE) > TTS_CACHE_MAX:
                    TTS_CACHE.popitem(last=False)
        except Exception as e:
            return jsonify({"error": f"Lỗi tạo giọng đọc TTS: {e}"}), 500

    response = send_file(
        io.BytesIO(cached_bytes),
        mimetype="audio/mpeg",
        as_attachment=False,
        download_name="chunk.mp3",
    )
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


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
