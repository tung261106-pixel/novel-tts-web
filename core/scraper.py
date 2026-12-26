# File: core/scraper.py
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Tuple, List, Optional, Dict, Any
from urllib.parse import urljoin, quote
import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

try:
    import cloudscraper
except ImportError:
    cloudscraper = None


class NovelScraper:
    """
    Bộ bóc tách văn bản truyện chữ tốc độ cao:
    - Chỉ tải đúng URL người dùng dán vào (không nhảy nhầm sang web khác).
    - Cache RAM 25 chương gần nhất để chuyển chương tức thì khi Prefetch.
    - Hỗ trợ gắn Cookie đăng nhập trực tiếp theo tên miền (không gửi Cookie qua proxy ngoài).
    - Hỗ trợ đọc trực tiếp văn bản dán tay (Paste Text).
    """

    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
        "Upgrade-Insecure-Requests": "1",
    }

    CONTENT_SELECTORS = [
        "#chapter-c",
        ".chapter-c",
        "#vungdoc",
        ".vung-doc",
        "#chapt-content",
        ".box-chap",
        "#chapter-content",
        ".chapter-content",
        ".reading-content",
        ".text-left",
        "#content",
        ".entry-content",
        "article",
        "main",
    ]

    JUNK_PATTERNS = [
        r"(?i)^\s*(chương\s+trước|chương\s+sau|chương\s+tiếp|mục\s+lục|báo\s+lỗi\s+chương|bình\s+luận)\s*$",
        r"(?i)^\s*(bản\s*dịch|dịch\s*ai|convert|\s|/|\|)+$",
        r"(?i).*xác\s+thực\s+bảo\s+mật.*",
        r"(?i).*đang\s+kiểm\s+tra\s+linh\s+căn.*",
        r"(?i).*quá\s+trình\s+này\s+diễn\s+ra\s+tự\s+động.*",
        r"(?i).*quản\s+lý\s+tên\s+riêng.*",
        r"(?i).*bôi\s+đen\s+chữ\s+trong\s+chương\s+truyện.*",
        r"(?i).*không\s+tìm\s+thấy\s+chương\s+phù\s+hợp.*",
        r"(?i)hãy\s+bấm\s+vào\s+đây\s+để\s+báo\s+lỗi.*",
        r"(?i)nguồn\s*:\s*http.*",
        r"(?i)truyện\s+được\s+đăng\s+tại.*",
        r"(?i)quảng\s+cáo.*",
    ]

    LOGIN_WALL_MARKERS = [
        "vui lòng đăng nhập",
        "đăng nhập để đọc",
        "bạn cần đăng nhập",
        "đăng nhập để tiếp tục",
        "login to read",
        "please log in",
        "chỉ dành cho thành viên",
        "mở khóa chương",
    ]

    VN_ACCENT_REGEX = re.compile(
        r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ"
        r"ÀÁẠẢÃÂẦẤẬẨẪĂẰẮẶẲẴÈÉẸẺẼÊỀẾỆỂỄÌÍỊỈĨÒÓỌỎÕÔỒỐỘỔỖƠỜỚỢỞỠÙÚỤỦŨƯỪỨỰỬỮỲÝỴỶỸĐ]"
    )

    VALID_CHARS_REGEX = re.compile(
        r"[^a-zA-Z0-9\s.,!?;:'\"()\[\]\-–—…“”‘’/\\+%&\u00C0-\u024F\u1E00-\u1EFF]"
    )

    MIN_CHAPTER_CHARS = 500
    MIN_VN_ACCENTS = 80

    # Cache RAM 25 chương gần nhất (giữ 30 phút)
    _chapter_cache: Dict[str, Dict[str, Any]] = {}
    _cffi_session = None
    CACHE_TTL = 1800
    MAX_CACHE_SIZE = 25

    @staticmethod
    def _is_alive_tag(el) -> bool:
        return (
            el is not None
            and not getattr(el, "decomposed", False)
            and isinstance(getattr(el, "attrs", None), dict)
        )

    @classmethod
    def _sanitize_cookie(cls, cookie: str) -> str:
        if not cookie:
            return ""
        cleaned = re.sub(r"[\r\n\t]+", " ", str(cookie)).strip()
        cleaned = re.sub(r"(?i)^cookie\s*:\s*", "", cleaned).strip()
        return cleaned

    @classmethod
    def _build_headers(cls, url: str, cookie: str = "", native_cffi: bool = False) -> dict:
        if native_cffi:
            headers = {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        else:
            headers = dict(cls.HEADERS)

        m = re.match(r"^(https?://[^/]+)", url)
        if m:
            headers["Referer"] = m.group(1) + "/"
        if cookie:
            headers["Cookie"] = cookie
        return headers

    @classmethod
    def _count_vn_accents(cls, text: str) -> int:
        if not text:
            return 0
        return len(cls.VN_ACCENT_REGEX.findall(text))

    @classmethod
    def _is_valid_chapter_text(cls, cleaned_text: str) -> bool:
        if not cleaned_text or len(cleaned_text) < cls.MIN_CHAPTER_CHARS:
            return False
        if cls._count_vn_accents(cleaned_text) < cls.MIN_VN_ACCENTS:
            return False
        lower_head = cleaned_text[:500].lower()
        if "đang kiểm tra linh căn" in lower_head or "không tìm thấy chương phù hợp" in lower_head:
            return False
        return True

    @classmethod
    def _detect_login_wall(cls, html_text: str) -> bool:
        if not html_text:
            return False
        lower_html = html_text.lower()
        return any(marker in lower_html for marker in cls.LOGIN_WALL_MARKERS)

    @classmethod
    def _get_direct_fast(cls, url: str, timeout: int = 6, cookie: str = "") -> str:
        """Tải trực tiếp nhanh (timeout ngắn 6s) bằng curl_cffi -> cloudscraper -> requests."""
        # 1. curl_cffi (nhanh nhất, giữ TLS chuẩn Chrome)
        if cffi_requests is not None:
            try:
                headers = cls._build_headers(url, cookie=cookie, native_cffi=True)
                if cookie:
                    # Không lưu cookie cá nhân vào session dùng chung
                    resp = cffi_requests.get(
                        url, headers=headers, impersonate="chrome124", timeout=timeout
                    )
                else:
                    if cls._cffi_session is None:
                        cls._cffi_session = cffi_requests.Session()
                    resp = cls._cffi_session.get(
                        url, headers=headers, impersonate="chrome124", timeout=timeout
                    )
                if resp.status_code == 200 and len(resp.text) > 500:
                    return resp.text
            except Exception:
                if not cookie:
                    cls._cffi_session = None

        # 2. Cloudscraper
        if cloudscraper is not None:
            try:
                scraper = cloudscraper.create_scraper(
                    browser={"browser": "chrome", "platform": "windows", "mobile": False}
                )
                resp = scraper.get(
                    url, headers=cls._build_headers(url, cookie=cookie), timeout=timeout
                )
                if resp.status_code == 200 and len(resp.text) > 500:
                    resp.encoding = resp.apparent_encoding or "utf-8"
                    return resp.text
            except Exception:
                pass

        # 3. Requests tiêu chuẩn
        try:
            resp = requests.get(
                url, headers=cls._build_headers(url, cookie=cookie), timeout=timeout
            )
            if resp.status_code == 200 and len(resp.text) > 500:
                resp.encoding = resp.apparent_encoding or "utf-8"
                return resp.text
        except Exception:
            pass

        return ""

    @classmethod
    def _fetch_same_url_parallel_fallback(
        cls, url: str, timeout: int = 10
    ) -> Optional[Tuple[str, str, Optional[str], Optional[str]]]:
        """
        Chạy song song các cổng trung gian trên CHÍNH URL GỐC (chỉ dùng khi KHÔNG có Cookie).
        Ai trả về văn bản Tiếng Việt hợp lệ trước sẽ lấy ngay, không phải chờ tuần tự.
        """
        encoded_url = quote(url, safe="")

        def _try_proxy_html(p_url: str):
            try:
                resp = requests.get(p_url, timeout=timeout)
                if resp.status_code == 200 and len(resp.text) > 600:
                    resp.encoding = "utf-8"
                    return cls._parse_html_to_chapter(resp.text, url)
            except Exception:
                pass
            return None

        def _try_jina():
            try:
                resp = requests.get(
                    f"https://r.jina.ai/{url}",
                    headers={"Accept": "text/plain", "X-Timeout": str(timeout)},
                    timeout=timeout + 2,
                )
                if resp.status_code == 200 and len(resp.text) > 600:
                    raw = resp.text
                    title = ""
                    m_title = re.search(r"^Title:\s*(.+)$", raw, re.M)
                    if m_title:
                        title = re.split(r"\s*[|-]\s*", m_title.group(1).strip())[0].strip()
                    if "Markdown Content:" in raw:
                        raw = raw.split("Markdown Content:", 1)[1]
                    cleaned = cls._clean_text(raw)
                    if cls._is_valid_chapter_text(cleaned):
                        if not title or "xác thực" in title.lower():
                            m_chap = re.search(r"(?:chuong|chapter)-(\d+)", url, re.I)
                            title = f"Chương {m_chap.group(1)}" if m_chap else "Chương truyện"
                        prev_u, next_u = cls._compute_url_nav_links(url)
                        return title, cleaned, prev_u, next_u
            except Exception:
                pass
            return None

        tasks = [
            (_try_proxy_html, f"https://api.allorigins.win/raw?url={encoded_url}"),
            (_try_proxy_html, f"https://api.codetabs.com/v1/proxy?quest={encoded_url}"),
            (_try_jina, None),
        ]

        with ThreadPoolExecutor(max_workers=3) as ex:
            futures = [
                ex.submit(fn, arg) if arg is not None else ex.submit(fn)
                for fn, arg in tasks
            ]
            for fut in as_completed(futures):
                result = fut.result()
                if result is not None:
                    return result
        return None

    @classmethod
    def _parse_html_to_chapter(
        cls, html_text: str, base_url: str
    ) -> Optional[Tuple[str, str, Optional[str], Optional[str]]]:
        if not html_text or len(html_text) < 500:
            return None

        soup = BeautifulSoup(html_text, "lxml")
        prev_url, next_url = cls._extract_nav_links(soup, base_url)

        for tag in list(soup(["script", "style", "nav", "footer", "iframe", "noscript", "aside", "form", "svg"])):
            if cls._is_alive_tag(tag):
                tag.decompose()

        title = cls._extract_chapter_title(soup, base_url)

        for tag in list(soup(["header", "button", "h1"])):
            if cls._is_alive_tag(tag):
                tag.decompose()

        for junk_div in list(
            soup.find_all(
                attrs={"class": re.compile(r"(ads|advert|banner|nav|pagination|comment|social|breadcrumb)", re.I)}
            )
        ):
            if cls._is_alive_tag(junk_div):
                junk_div.decompose()

        content_node = None
        for selector in cls.CONTENT_SELECTORS:
            node = soup.select_one(selector)
            if cls._is_alive_tag(node):
                test_clean = cls._clean_text(node.get_text("\n"))
                if cls._is_valid_chapter_text(test_clean):
                    content_node = node
                    break

        if not content_node:
            candidates = []
            for div in soup.find_all(["article", "main", "section", "div"]):
                if not cls._is_alive_tag(div):
                    continue
                test_clean = cls._clean_text(div.get_text("\n"))
                vn_score = cls._count_vn_accents(test_clean)
                if cls._is_valid_chapter_text(test_clean):
                    candidates.append((vn_score, len(test_clean), div))

            if candidates:
                max_vn = max(c[0] for c in candidates)
                best = [c for c in candidates if c[0] >= max_vn * 0.85]
                best.sort(key=lambda x: x[1])
                content_node = best[0][2]

        if not content_node or not cls._is_alive_tag(content_node):
            return None

        for br in list(content_node.find_all("br")):
            if cls._is_alive_tag(br):
                br.replace_with("\n")
        for block_tag in list(content_node.find_all(["p", "div", "h2", "h3", "h4", "li"])):
            if cls._is_alive_tag(block_tag):
                block_tag.append("\n")

        cleaned_text = cls._clean_text(content_node.get_text())
        if not cls._is_valid_chapter_text(cleaned_text):
            return None

        return title, cleaned_text, prev_url, next_url

    @classmethod
    def _make_cache_key(cls, url: str, cookie: str) -> str:
        if not cookie:
            return f"{url}::pub"
        h = hashlib.md5(cookie.encode("utf-8")).hexdigest()[:10]
        return f"{url}::auth_{h}"

    @classmethod
    def _get_from_cache(cls, cache_key: str):
        entry = cls._chapter_cache.get(cache_key)
        if not entry:
            return None
        if time.time() - entry["ts"] > cls.CACHE_TTL:
            cls._chapter_cache.pop(cache_key, None)
            return None
        return entry["data"]

    @classmethod
    def _save_to_cache(cls, cache_key: str, data):
        if len(cls._chapter_cache) >= cls.MAX_CACHE_SIZE:
            oldest_key = min(cls._chapter_cache, key=lambda k: cls._chapter_cache[k]["ts"])
            cls._chapter_cache.pop(oldest_key, None)
        cls._chapter_cache[cache_key] = {"ts": time.time(), "data": data}

    @classmethod
    def fetch_chapter(
        cls, url: str, timeout: int = 7, cookie: str = ""
    ) -> Tuple[str, List[str], Optional[str], Optional[str]]:
        """
        Tải và bóc tách chương truyện nhanh gọn.
        Trả về: (title, chunks, prev_url, next_url)
        """
        clean_cookie = cls._sanitize_cookie(cookie)
        cache_key = cls._make_cache_key(url, clean_cookie)

        cached = cls._get_from_cache(cache_key)
        if cached is not None:
            return cached

        default_prev, default_next = cls._compute_url_nav_links(url)

        # Bước 1: Tải trực tiếp tới đúng URL gốc (gửi kèm Cookie nếu có)
        html_text = cls._get_direct_fast(url, timeout=timeout, cookie=clean_cookie)
        if html_text:
            parsed = cls._parse_html_to_chapter(html_text, url)
            if parsed is not None:
                title, cleaned_text, prev_url, next_url = parsed
                chunks = cls._finalize_chunks(title, cleaned_text)
                result = (title, chunks, (prev_url or default_prev), (next_url or default_next))
                cls._save_to_cache(cache_key, result)
                return result

        # Nếu đã gửi Cookie mà vẫn không lấy được -> báo rõ (tuyệt đối không gửi Cookie qua proxy ngoài)
        if clean_cookie:
            raise ValueError(
                "Đã gửi Cookie nhưng không đọc được nội dung chương. "
                "Cookie có thể đã hết hạn hoặc web chặn IP máy chủ Render. "
                "Hãy cập nhật Cookie mới hoặc dùng nút '📋 Dán chữ' để đọc ngay!"
            )

        # Nếu phát hiện tường đăng nhập
        if html_text and cls._detect_login_wall(html_text):
            raise ValueError(
                "Trang này yêu cầu ĐĂNG NHẬP mới xem được full chương. "
                "Hãy dán Cookie tài khoản vào nút '🔑 Cookie', hoặc copy nội dung vào nút '📋 Dán chữ'!"
            )

        # Bước 2 (chỉ cho link công khai): chạy song song các cổng trung gian trên đúng URL gốc
        fallback = cls._fetch_same_url_parallel_fallback(url, timeout=10)
        if fallback is not None:
            title, cleaned_text, prev_url, next_url = fallback
            chunks = cls._finalize_chunks(title, cleaned_text)
            result = (title, chunks, (prev_url or default_prev), (next_url or default_next))
            cls._save_to_cache(cache_key, result)
            return result

        raise ValueError(
            f"Không tải được chương từ {url} (web chặn bot hoặc cần đăng nhập). "
            f"Bạn hãy thử gắn '🔑 Cookie' hoặc dùng '📋 Dán chữ'!"
        )

    @classmethod
    def parse_raw_text(cls, title: str, raw_text: str) -> Tuple[str, List[str]]:
        """Xử lý trực tiếp văn bản copy-paste từ web yêu cầu đăng nhập."""
        clean_title = (title or "").strip() or "Chương dán trực tiếp"
        cleaned_text = cls._clean_text(raw_text)
        if len(cleaned_text) < 20:
            raise ValueError("Nội dung văn bản quá ngắn để đọc!")
        chunks = cls._finalize_chunks(clean_title, cleaned_text)
        return clean_title, chunks

    @classmethod
    def _finalize_chunks(cls, title: str, cleaned_text: str) -> List[str]:
        # Cắt đoạn ~350 ký tự giúp Edge-TTS tạo câu đầu tiên cực nhanh (~0.4-0.8s)
        chunks = cls.split_into_chunks(cleaned_text, max_chars=350)
        if chunks:
            first_lower = chunks[0].lower().strip()
            title_lower = title.lower().strip()
            if (
                title_lower
                and title_lower != "chương dán trực tiếp"
                and not first_lower.startswith(title_lower)
            ):
                chunks.insert(0, f"{title}.")
        return chunks

    @classmethod
    def _compute_url_nav_links(cls, url: str) -> Tuple[Optional[str], Optional[str]]:
        prev_url: Optional[str] = None
        next_url: Optional[str] = None
        match = re.search(r"(chuong-|chapter-)(\d+)([^/\d]*)$", url, re.I)
        if match:
            prefix, num_str, suffix = match.groups()
            chap_num = int(num_str)
            base_prefix = url[: match.start()]
            next_url = f"{base_prefix}{prefix}{chap_num + 1}{suffix}"
            if chap_num > 1:
                prev_url = f"{base_prefix}{prefix}{chap_num - 1}{suffix}"
        return prev_url, next_url

    @classmethod
    def _extract_chapter_title(cls, soup: BeautifulSoup, url: str) -> str:
        chap_num = ""
        if soup.title and soup.title.get_text(strip=True):
            m = re.search(r"(?i)(chương\s+\d+)", soup.title.get_text(strip=True))
            if m:
                chap_num = m.group(1).title()

        if not chap_num:
            m_url = re.search(r"(?:chuong|chapter)-(\d+)", url, re.I)
            if m_url:
                chap_num = f"Chương {m_url.group(1)}"

        chap_name = ""
        for sel in [
            ".chapter-title",
            "#chapter-title",
            ".chap-title",
            "h2.chapter-title",
            "article h1",
            "main h1",
            "header h1",
            "h1",
        ]:
            node = soup.select_one(sel)
            if cls._is_alive_tag(node):
                text = re.sub(r"\s+", " ", node.get_text(strip=True))
                if text and len(text) > 1 and "xác thực" not in text.lower():
                    chap_name = text
                    break

        if chap_name:
            if re.search(r"(?i)^chương\s+\d+", chap_name):
                return chap_name
            return f"{chap_num}: {chap_name}" if chap_num else chap_name

        if chap_num:
            return chap_num

        if soup.title and soup.title.get_text(strip=True):
            return re.split(r"\s*[|-]\s*", soup.title.get_text(strip=True))[0].strip()

        return "Chương truyện"

    @classmethod
    def _extract_nav_links(cls, soup: BeautifulSoup, base_url: str) -> Tuple[Optional[str], Optional[str]]:
        prev_url: Optional[str] = None
        next_url: Optional[str] = None

        def _is_valid_href(tag) -> Optional[str]:
            if not cls._is_alive_tag(tag):
                return None
            raw_cls = tag.attrs.get("class") or []
            classes = " ".join(str(c) for c in raw_cls).lower() if isinstance(raw_cls, list) else str(raw_cls).lower()
            if "disabled" in classes or "isdisabled" in classes or "disabled" in tag.attrs:
                return None
            href = str(tag.attrs.get("href") or "").strip()
            if not href or href.startswith("#") or href.lower().startswith("javascript:"):
                return None
            return urljoin(base_url, href)

        for sel in ["#prev_chap", "a.prev-chap", "a.btn-prev", "a[rel='prev']"]:
            link = _is_valid_href(soup.select_one(sel))
            if link:
                prev_url = link
                break

        for sel in ["#next_chap", "a.next-chap", "a.btn-next", "a[rel='next']"]:
            link = _is_valid_href(soup.select_one(sel))
            if link:
                next_url = link
                break

        if not prev_url or not next_url:
            for a_tag in soup.find_all("a", href=True):
                valid_link = _is_valid_href(a_tag)
                if not valid_link:
                    continue
                text = a_tag.get_text(" ", strip=True).lower()
                title_attr = str(a_tag.attrs.get("title") or "").lower()
                combined = f"{text} {title_attr}"
                if not next_url and re.search(r"(chương\s+tiếp|chương\s+sau|tiếp\s+theo|next\s+chapter)", combined):
                    next_url = valid_link
                elif not prev_url and re.search(r"(chương\s+trước|trước\s+đó|prev\s+chapter)", combined):
                    prev_url = valid_link

        if not next_url or not prev_url:
            fb_prev, fb_next = cls._compute_url_nav_links(base_url)
            prev_url = prev_url or fb_prev
            next_url = next_url or fb_next

        return prev_url, next_url

    @classmethod
    def _clean_text(cls, text: str) -> str:
        if not text:
            return ""
        lines = text.splitlines()
        cleaned_lines = []

        for raw_line in lines:
            raw_line = raw_line.strip()
            if not raw_line or raw_line.count("_") >= 3:
                continue

            line = cls.VALID_CHARS_REGEX.sub("", raw_line)
            line = re.sub(r"\s+", " ", line).strip()
            if not line:
                continue

            line = re.sub(
                r"(?i)^(?:bản\s*dịch\s*dịch\s*ai\s*convert|bản\s*dịch\s+dịch\s*ai|dịch\s*ai\s*convert)\s*",
                "",
                line,
            ).strip()
            if not line:
                continue

            if any(re.search(pattern, line) for pattern in cls.JUNK_PATTERNS):
                continue

            line = re.sub(r",\s*,+", ",", line)
            line = re.sub(r"\.\s*\.(?!\.)", ".", line)
            cleaned_lines.append(line)

        return "\n".join(cleaned_lines)

    @classmethod
    def split_into_chunks(cls, text: str, max_chars: int = 350) -> List[str]:
        sentences = re.split(r"(?<=[.!?…])\s+|\n+", text)
        chunks: List[str] = []
        current_chunk = ""

        for sentence in sentences:
            sentence = sentence.strip()
            if not sentence:
                continue

            if len(sentence) > max_chars:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                    current_chunk = ""
                sub_parts = re.split(r"(?<=[,;:])\s+", sentence)
                for part in sub_parts:
                    if len(current_chunk) + len(part) + 1 <= max_chars:
                        current_chunk = f"{current_chunk} {part}".strip()
                    else:
                        if current_chunk:
                            chunks.append(current_chunk.strip())
                        current_chunk = part
                continue

            if len(current_chunk) + len(sentence) + 1 <= max_chars:
                current_chunk = f"{current_chunk} {sentence}".strip()
            else:
                if current_chunk:
                    chunks.append(current_chunk.strip())
                current_chunk = sentence

        if current_chunk:
            chunks.append(current_chunk.strip())

        return chunks
