import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
TR_TZ = timezone(timedelta(hours=3))
MAX_ITEMS = 60
MAX_DESC_LEN = 200
MAX_TEXT_LEN = 1500
URL_PATTERN = re.compile(r"https?://[^\s<>)\]]+")


class FihristParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.in_target_div = False
        self.div_depth = 0
        self.in_link = False
        self.current_href = ""
        self.current_text: list[str] = []
        self.items: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "div":
            classes = attr_map.get("class", "").split()
            if self.in_target_div:
                self.div_depth += 1
            elif "fihrist-item" in classes:
                self.in_target_div = True
                self.div_depth = 1
        elif self.in_target_div and tag.lower() == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.in_link = True
                self.current_href = href
                self.current_text = []

    def handle_data(self, data: str) -> None:
        if self.in_link:
            self.current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "a" and self.in_link:
            title = re.sub(r"\s+", " ", "".join(self.current_text)).strip()
            title = re.sub(r"^[\s–—\-]+", "", title).strip()
            href = self.current_href
            if href.startswith("/"):
                href = "https://www.resmigazete.gov.tr" + href
            elif not href.startswith("http"):
                href = "https://www.resmigazete.gov.tr/" + href.lstrip("/")
            if title and href:
                self.items.append((title, href))
            self.in_link = False
            self.current_href = ""
            self.current_text = []
        elif lower == "div" and self.in_target_div:
            self.div_depth -= 1
            if self.div_depth <= 0:
                self.in_target_div = False
                self.div_depth = 0


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"} and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            text = data.strip()
            if text:
                self.chunks.append(text)


def log(message: str) -> None:
    print(message, flush=True)


def clean_text(text: str, max_len: int | None = None) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len is not None and len(text) > max_len:
        return text[:max_len].rstrip() + "..."
    return text


def decode_bytes(raw: bytes, url: str = "") -> str:
    if "/eskiler/" in url:
        for enc in ("windows-1254", "utf-8"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")
    for enc in ("utf-8", "windows-1254"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def http_request_bytes(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: int = 30,
    retries: int = 2,
    retry_delay: float = 2.0,
) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(retry_delay * (attempt + 1))
    raise RuntimeError(f"{url} istegi basarisiz: {last_error}")


def load_lines(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes: bytes, source_name: str, limit: int, default_date: str) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for entry in entries[:limit]:
        title = ""
        link = ""
        pub_date = default_date
        desc = ""
        for child in entry:
            tag = child.tag.split("}")[-1].lower()
            if tag == "title":
                title = clean_text(child.text or "")
            elif tag == "link":
                link = (child.text or child.attrib.get("href") or "").strip()
            elif tag in {"pubdate", "published", "updated"}:
                if child.text and child.text.strip():
                    pub_date = clean_text(child.text, 40)
            elif tag in {"description", "summary", "encoded"}:
                desc = clean_text(child.text or "", MAX_DESC_LEN)
        if title and link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "date": pub_date,
                    "source": source_name,
                    "description": desc,
                }
            )
    return items


def fetch_official_gazette(today_str: str, statuses: list[str]) -> list[dict]:
    log("Resmî Gazete okunuyor...")
    url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    try:
        raw = http_request_bytes(url, timeout=30, retries=2)
        text = decode_bytes(raw, url)
        parser = FihristParser()
        parser.feed(text)
        items = [
            {
                "title": title,
                "url": link,
                "date": today_str,
                "source": "Resmî Gazete",
                "description": "",
            }
            for title, link in parser.items
        ]
        log(f"{len(items)} madde alındı (Resmî Gazete)")
        statuses.append(f"Resmî Gazete: {len(items)} madde")
        return items
    except Exception as exc:
        msg = f"Resmî Gazete: HATA ({exc})"
        log(msg)
        statuses.append(msg)
        return []


def fetch_ogm_rss(today_str: str, statuses: list[str]) -> list[dict]:
    log("OGM RSS okunuyor...")
    url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = http_request_bytes(url, timeout=30, retries=2)
        items = parse_rss_items(raw, "OGM", 15, today_str)
        log(f"{len(items)} madde alındı (OGM)")
        statuses.append(f"OGM RSS: {len(items)} madde")
        return items
    except Exception as exc:
        msg = f"OGM RSS: HATA ({exc})"
        log(msg)
        statuses.append(msg)
        return []


def fetch_google_news(interests: list[str], today_str: str, statuses: list[str]) -> list[dict]:
    items: list[dict] = []
    for interest in interests:
        log(f"Google Haberler aranıyor: {interest}...")
        query = urllib.parse.quote(interest) + "+when:1d"
        url = f"https://news.google.com/rss/search?q={query}&hl=tr&gl=TR&ceid=TR:tr"
        try:
            raw = http_request_bytes(url, timeout=30, retries=2)
            found = parse_rss_items(raw, "Google Haberler", 5, today_str)
            items.extend(found)
            log(f"{len(found)} madde alındı (Google Haberler - {interest})")
            statuses.append(f"Google Haberler ({interest}): {len(found)} madde")
        except Exception as exc:
            msg = f"Google Haberler ({interest}): HATA ({exc})"
            log(msg)
            statuses.append(msg)
    return items


def fetch_extra_feeds(feed_urls: list[str], today_str: str, statuses: list[str]) -> list[dict]:
    if not feed_urls:
        statuses.append("Ek RSS: kaynaklar.txt boş veya yok (atlandı)")
        return []
    items: list[dict] = []
    for feed_url in feed_urls:
        log(f"Ek RSS okunuyor: {feed_url}...")
        try:
            raw = http_request_bytes(url=feed_url, timeout=30, retries=2)
            found = parse_rss_items(raw, feed_url, 10, today_str)
            items.extend(found)
            log(f"{len(found)} madde alındı ({feed_url})")
            statuses.append(f"RSS ({feed_url}): {len(found)} madde")
        except Exception as exc:
            msg = f"RSS ({feed_url}): HATA ({exc})"
            log(msg)
            statuses.append(msg)
    return items


def fetch_seen_urls(repo: str, token: str) -> set[str]:
    seen: set[str] = set()
    if not repo or not token:
        return seen
    log("Son 7 issue kontrol ediliyor...")
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = http_request_bytes(url, headers=headers, timeout=30, retries=2)
        issues = json.loads(decode_bytes(raw))
        for issue in issues:
            body = issue.get("body") or ""
            for match in URL_PATTERN.findall(body):
                seen.add(match.rstrip(".,)"))
        log(f"{len(seen)} önceki bağlantı bulundu")
    except Exception as exc:
        log(f"Önceki issue bağlantıları okunamadı: {exc}")
    return seen


def call_gemini_rest(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8")
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            raw = http_request_bytes(
                url=url,
                method="POST",
                headers=headers,
                body=payload,
                timeout=180,
                retries=0,
            )
            data = json.loads(raw.decode("utf-8"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates yanıtı")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text_parts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
            combined = "".join(text_parts).strip()
            if not combined:
                raise RuntimeError("Boş metin yanıtı")
            return combined
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                log(f"Gemini hatası ({model}), 20 sn bekleniyor: {exc}")
                time.sleep(20)
    raise RuntimeError(f"{model} yanıt vermedi: {last_error}")


def call_gemini_with_fallback(prompt: str, api_key: str, primary_model: str, fallback_model: str) -> tuple[str, str]:
    try:
        text = call_gemini_rest(primary_model, api_key, prompt)
        return text, primary_model
    except Exception as primary_err:
        log(f"Yedek modele geçiliyor ({fallback_model})...")
        try:
            text = call_gemini_rest(fallback_model, api_key, prompt)
            return text, f"{fallback_model} (yedek; ana hata: {primary_err})"
        except Exception as fallback_err:
            raise RuntimeError(f"Ana ({primary_model}): {primary_err} | Yedek ({fallback_model}): {fallback_err}")


def extract_json_array(text: str) -> list[dict]:
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("JSON dizisi bulunamadı")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, list):
        raise ValueError("JSON kök yapısı liste değil")
    return parsed


def fetch_article_text(url: str, fallback_text: str) -> str:
    try:
        raw = http_request_bytes(url, timeout=30, retries=2)
        html_text = decode_bytes(raw, url)
        parser = TextExtractor()
        parser.feed(html_text)
        plain = re.sub(r"\s+", " ", " ".join(parser.chunks)).strip()
        if plain:
            return plain[:MAX_TEXT_LEN]
    except Exception:
        pass
    return fallback_text[:MAX_TEXT_LEN]


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload_dict: dict = {"title": title, "body": body}
    if owner:
        payload_dict["assignees"] = [owner]
    payload = json.dumps(payload_dict).encode("utf-8")
    raw = http_request_bytes(url=url, method="POST", headers=headers, body=payload, timeout=30, retries=2)
    response = json.loads(raw.decode("utf-8"))
    return response.get("html_url", "")


def build_html_bulletin(markdown_text: str, issue_url: str) -> str:
    lines = markdown_text.splitlines()
    html_parts = ["<html><body>"]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("### "):
            html_parts.append(f"<h3>{html.escape(stripped[4:])}</h3>")
        elif stripped.startswith("## "):
            html_parts.append(f"<h2>{html.escape(stripped[3:])}</h2>")
        elif stripped.startswith("# "):
            html_parts.append(f"<h1>{html.escape(stripped[2:])}</h1>")
        else:
            escaped = html.escape(stripped)
            escaped = re.sub(
                r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
                r'<a href="\2">\1</a>',
                escaped,
            )
            escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
            html_parts.append(f"<p>{escaped}</p>")
    if issue_url:
        safe_url = html.escape(issue_url)
        html_parts.append(f'<hr><p><a href="{safe_url}">GitHub Issue Bağlantısı</a></p>')
    html_parts.append("</body></html>")
    return "\n".join(html_parts)


def send_email_if_configured(subject: str, markdown_text: str, issue_url: str) -> None:
    gmail_address = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    if not gmail_address or not gmail_password:
        log("E-posta bilgileri eksik, gönderim atlandı.")
        return
    log("E-posta gönderiliyor...")
    try:
        plain_body = markdown_text
        if issue_url:
            plain_body += f"\n\nGitHub Issue: {issue_url}"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = gmail_address
        msg["To"] = gmail_address
        msg.set_content(plain_body)
        msg.add_alternative(build_html_bulletin(markdown_text, issue_url), subtype="html")
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
            server.login(gmail_address, gmail_password)
            server.send_message(msg)
        log("E-posta başarıyla gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def main() -> None:
    now_tr = datetime.now(TR_TZ)
    today_iso = now_tr.strftime("%Y-%m-%d")
    today_tr_title = now_tr.strftime("%d.%m.%Y")
    issue_title = f"Günlük bülten - {today_tr_title}"

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()

    log("İlgi alanları okunuyor...")
    interests = load_lines("ilgi_alanlari.txt")
    extra_feeds = load_lines("kaynaklar.txt")

    statuses: list[str] = []
    raw_items: list[dict] = []
    raw_items.extend(fetch_official_gazette(today_iso, statuses))
    raw_items.extend(fetch_ogm_rss(today_iso, statuses))
    raw_items.extend(fetch_google_news(interests, today_iso, statuses))
    raw_items.extend(fetch_extra_feeds(extra_feeds, today_iso, statuses))

    seen_urls = fetch_seen_urls(repo, token)
    deduped: list[dict] = []
    seen_in_run: set[str] = set()
    for item in raw_items:
        url = item["url"].rstrip(".,)")
        if url in seen_in_run or url in seen_urls:
            continue
        seen_in_run.add(url)
        item["description"] = clean_text(item.get("description", ""), MAX_DESC_LEN)
        deduped.append(item)
        if len(deduped) >= MAX_ITEMS:
            break

    log(f"Filtrelenmiş toplam madde: {len(deduped)}")

    status_block = "\n\n### Kaynak durumu\n" + "\n".join(f"- {s}" for s in statuses)

    if not deduped:
        body = f"# {issue_title}\n\nBugün seçilecek yeni madde bulunamadı." + status_block
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        send_email_if_configured(issue_title, body, issue_url)
        return

    numbered_list = [
        {
            "numara": idx + 1,
            "baslik": item["title"],
            "kaynak": item["source"],
            "tarih": item["date"],
            "aciklama": item["description"],
        }
        for idx, item in enumerate(deduped)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre listeden her ilgi alanı için en ilgili en fazla 3 madde seç "
        "(toplamda en fazla 10 madde). Yalnızca listedeki numaraları kullan, listede olmayan madde uydurma. "
        'Yanıtı yalnızca şu JSON biçiminde ver: [{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(numbered_list, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    try:
        selection_raw, used_select_model = call_gemini_with_fallback(
            selection_prompt, api_key, primary_model, fallback_model
        )
        selection_data = extract_json_array(selection_raw)
    except Exception as exc:
        log(f"Gemini seçim hatası: {exc}")
        preview_lines = [
            f"- {item['title']} [{item['source']}] ({item['url']})" for item in deduped[:20]
        ]
        fallback_body = (
            f"# Gemini'ye ulaşılamadı\n\n"
            f"**Hata:** {exc}\n\n"
            f"**Toplanan başlıklar (en fazla 20):**\n"
            + ("\n".join(preview_lines) if preview_lines else "- Başlık yok")
            + status_block
        )
        issue_url = (
            create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", fallback_body)
            if repo and token
            else ""
        )
        send_email_if_configured("Gemini'ye ulaşılamadı", fallback_body, issue_url)
        return

    time.sleep(5)

    selected_groups: list[dict] = []
    chosen_indices: set[int] = set()
    total_selected = 0
    for entry in selection_data:
        if not isinstance(entry, dict):
            continue
        interest_name = str(entry.get("ilgi_alani", "")).strip()
        raw_nums = entry.get("maddeler") or []
        valid_nums: list[int] = []
        for n in raw_nums:
            if isinstance(n, int) and 1 <= n <= len(deduped) and len(valid_nums) < 3 and total_selected < 10:
                valid_nums.append(n)
                chosen_indices.add(n)
                total_selected += 1
        if interest_name:
            selected_groups.append({"ilgi_alani": interest_name, "maddeler": valid_nums})

    if not chosen_indices:
        log("Seçilecek madde bulunamadı, 2. Gemini çağrısı yapılmıyor.")
        body = f"# {issue_title}\n\nBugün seçilecek yeni madde bulunamadı." + status_block
        issue_url = create_github_issue(repo, token, owner, issue_title, body) if repo and token else ""
        send_email_if_configured(issue_title, body, issue_url)
        return

    log(f"{len(chosen_indices)} madde için içerik getiriliyor...")
    articles_payload: list[dict] = []
    for num in sorted(chosen_indices):
        item = deduped[num - 1]
        fallback = f"{item['title']} - {item['description']}".strip(" -")
        plain_text = fetch_article_text(item["url"], fallback)
        articles_payload.append(
            {
                "numara": num,
                "baslik": item["title"],
                "baglanti": item["url"],
                "kaynak": item["source"],
                "tarih": item["date"],
                "icerik": plain_text,
            }
        )

    summary_prompt = (
        "Yalnızca verilen metinlere dayan, bilgi uydurma. Başlıkları ve bağlantıları aynen koru. "
        "Yabancı dildeki haberleri Türkçe özetle. Şu Markdown biçiminde bülten yaz:\n"
        "- Her ilgi alanı için bir ara başlık (### ...).\n"
        "- Her madde: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altında 2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        '- İçeriği olmayan ilgi alanı için "Bugün yeni bir şey yok." yaz.\n\n'
        f"İlgi alanları: {json.dumps(interests, ensure_ascii=False)}\n"
        f"Gruplar: {json.dumps(selected_groups, ensure_ascii=False)}\n"
        f"Metinler: {json.dumps(articles_payload, ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin_md, used_summary_model = call_gemini_with_fallback(
            summary_prompt, api_key, primary_model, fallback_model
        )
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        preview_lines = [
            f"- {item['title']} [{item['source']}] ({item['url']})" for item in deduped[:20]
        ]
        fallback_body = (
            f"# Gemini'ye ulaşılamadı\n\n"
            f"**Hata:** {exc}\n\n"
            f"**Toplanan başlıklar (en fazla 20):**\n"
            + "\n".join(preview_lines)
            + status_block
        )
        issue_url = (
            create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", fallback_body)
            if repo and token
            else ""
        )
        send_email_if_configured("Gemini'ye ulaşılamadı", fallback_body, issue_url)
        return

    final_body = (
        f"{bulletin_md.strip()}\n\n"
        f"---\nModel bilgisi: seçim={used_select_model}, özet={used_summary_model}"
        f"{status_block}"
    )

    issue_url = ""
    if repo and token:
        log("GitHub issue açılıyor...")
        issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
        log(f"Issue açıldı: {issue_url}")

    send_email_if_configured(issue_title, final_body, issue_url)


if __name__ == "__main__":
    main()
