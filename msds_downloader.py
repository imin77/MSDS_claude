import os
import sys
import re
import logging
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import urllib3

import requests
from requests.exceptions import ConnectionError, Timeout, RequestException

# SSL certificate verification is disabled for corporate proxy compatibility.
# Suppress the resulting InsecureRequestWarning globally.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent


def setup_logger() -> logging.Logger:
    log_dir = get_base_dir() / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"msds_downloader_{datetime.now().strftime('%Y%m%d')}.log"

    logger = logging.getLogger("msds_downloader")
    logger.setLevel(logging.DEBUG)

    if not logger.handlers:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                              datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(fh)

    return logger


logger = setup_logger()


# ---------------------------------------------------------------------------
# Download logic
# ---------------------------------------------------------------------------

BASE_URLS = [
    "https://www.sigmaaldrich.com/KR/ko/sds/sigma/{code}?userType=anonymous",
    "https://www.sigmaaldrich.com/KR/ko/sds/sial/{code}?userType=anonymous",
]

# Browser-like headers so the server returns normal HTML/PDF (not a bot block)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/pdf,*/*;q=0.8"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

REQUEST_TIMEOUT = 30  # seconds


def _is_pdf(content: bytes, headers: dict) -> bool:
    ct = headers.get("Content-Type", "")
    cd = headers.get("Content-Disposition", "")
    return (
        "application/pdf" in ct
        or ".pdf" in cd.lower()
        or (len(content) >= 5 and content[:5] == b"%PDF-")
    )


def _extract_pdf_url(html_bytes: bytes, page_url: str) -> str | None:
    """
    Scan the HTML/JS source of a page for a PDF link.
    Returns the first candidate URL (preferring sigmaaldrich.com), or None.
    """
    try:
        text = html_bytes.decode("utf-8", errors="replace")
    except Exception:
        return None

    patterns = [
        # HTML attributes: href / src / data-* with .pdf
        r'(?:href|src|data-src|data-href|data-url)\s*=\s*["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
        # JSON keys commonly used for PDF URLs
        r'"(?:url|pdfUrl|sdsUrl|sdsLink|downloadUrl|fileUrl|documentUrl|assetUrl|link)"\s*:\s*"([^"]+\.pdf[^"]*)"',
        # <iframe> / <embed> / <object> tags
        r'<(?:iframe|embed|object)[^>]+(?:src|data)\s*=\s*["\']([^"\']+\.pdf[^"\']*)["\']',
        # JavaScript: window.open(...)
        r'window\.open\s*\(\s*["\']([^"\']+\.pdf[^"\']*)["\']',
        # Fallback: any quoted string that ends with .pdf
        r'["\']([^"\']*\.pdf(?:\?[^"\']*)?)["\']',
    ]

    sigma_hits: list[str] = []
    other_hits: list[str] = []

    for pattern in patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            raw = m.group(1).strip()
            if not raw:
                continue
            abs_url = raw if raw.startswith("http") else urljoin(page_url, raw)
            if "sigmaaldrich" in abs_url:
                if abs_url not in sigma_hits:
                    sigma_hits.append(abs_url)
            else:
                if abs_url not in other_hits:
                    other_hits.append(abs_url)

    candidates = sigma_hits or other_hits
    if candidates:
        logger.debug("PDF URL 후보: %s", candidates[0])
        return candidates[0]
    return None


def _make_session() -> requests.Session:
    """
    Create a requests Session with:
    - SSL verification disabled (corporate proxy / self-signed cert environments)
    - Windows / OS system proxy settings applied automatically
    """
    import urllib.request as _urllib_req

    session = requests.Session()
    session.verify = False  # disable SSL verification globally for this session

    # Apply OS / Windows system proxy settings (reads IE/system proxy on Windows)
    try:
        sys_proxies = _urllib_req.getproxies()
        if sys_proxies:
            session.proxies.update(sys_proxies)
            logger.info("시스템 프록시 적용: %s", list(sys_proxies.keys()))
    except Exception as exc:
        logger.debug("프록시 감지 실패 (무시): %s", exc)

    return session


def _fetch_pdf_bytes(session: requests.Session, url: str,
                     extra_headers: dict | None = None) -> bytes | None:
    """
    GET url and return raw PDF bytes, or None.

    Handles two cases:
    1. Server returns the PDF directly (Content-Type: application/pdf or %PDF- magic).
    2. Server returns an HTML page that embeds a link to the actual PDF –
       we parse the HTML, follow the link, and download the real PDF.
    """
    h = dict(HEADERS)
    if extra_headers:
        h.update(extra_headers)

    try:
        resp = session.get(url, headers=h, timeout=REQUEST_TIMEOUT)
    except (ConnectionError, Timeout):
        raise
    except RequestException as exc:
        logger.error("요청 오류 (%s): %s", url, exc)
        return None

    if resp.status_code != 200:
        logger.warning("HTTP %d: %s", resp.status_code, url)
        return None

    content = resp.content
    resp_headers = dict(resp.headers)

    # ── Case 1: direct PDF ────────────────────────────────────────────────
    if _is_pdf(content, resp_headers):
        logger.info("직접 PDF 응답 (%d bytes): %s", len(content), url)
        return content

    # ── Case 2: HTML page – try to extract embedded PDF link ─────────────
    ct = resp_headers.get("Content-Type", "")
    if "text/html" in ct or (content and content[:1] == b"<"):
        logger.info("HTML 응답 수신 – PDF URL 추출 시도: %s", url)
        pdf_url = _extract_pdf_url(content, url)

        if pdf_url:
            logger.info("HTML에서 PDF URL 발견: %s", pdf_url)
            try:
                pdf_resp = session.get(
                    pdf_url,
                    headers={**h, "Referer": url, "Accept": "application/pdf,*/*"},
                    timeout=REQUEST_TIMEOUT,
                )
            except (ConnectionError, Timeout):
                raise
            except RequestException as exc:
                logger.error("PDF URL 요청 오류: %s", exc)
                return None

            if pdf_resp.status_code == 200:
                pdf_content = pdf_resp.content
                if _is_pdf(pdf_content, dict(pdf_resp.headers)):
                    logger.info("PDF 다운로드 완료 (%d bytes): %s",
                                len(pdf_content), pdf_url)
                    return pdf_content
                logger.warning("추출된 URL의 응답이 PDF가 아님: %s", pdf_url)
            else:
                logger.warning("PDF URL HTTP %d: %s", pdf_resp.status_code, pdf_url)
        else:
            logger.warning("HTML에서 PDF URL을 찾지 못함: %s", url)

    logger.warning("PDF 없음 (Content-Type: %s, URL: %s)", ct, url)
    return None


def _unique_filepath(folder: Path, product_code: str) -> Path:
    base = folder / f"{product_code}_MSDS.pdf"
    if not base.exists():
        return base
    idx = 1
    while True:
        candidate = folder / f"{product_code}_MSDS_{idx}.pdf"
        if not candidate.exists():
            return candidate
        idx += 1


def fetch_msds(product_code: str, save_folder: str,
               status_cb=None) -> dict:
    """
    Try each URL in BASE_URLS order and download the first PDF found.
    Returns {success, filepath, error, url_results}.
    """
    folder = Path(save_folder)
    url_results = []
    session = _make_session()

    for idx, url_template in enumerate(BASE_URLS, start=1):
        url = url_template.format(code=product_code)
        label = "sigma" if idx == 1 else "sial"

        if status_cb:
            status_cb(f"{idx}차 경로 조회 중 ({label})…")
        logger.info("URL 요청 [%s]: %s", label, url)

        try:
            pdf_bytes = _fetch_pdf_bytes(session, url)

            if pdf_bytes:
                if status_cb:
                    status_cb("파일 저장 중…")

                filepath = _unique_filepath(folder, product_code)
                try:
                    with open(filepath, "wb") as f:
                        f.write(pdf_bytes)
                except PermissionError:
                    msg = "선택한 폴더에 파일을 저장할 수 없습니다"
                    logger.error(msg)
                    return {"success": False, "filepath": None,
                            "error": msg, "url_results": url_results}
                except OSError as exc:
                    msg = f"파일 저장 중 오류가 발생했습니다: {exc}"
                    logger.error(msg)
                    return {"success": False, "filepath": None,
                            "error": msg, "url_results": url_results}

                logger.info("[%s] 저장 완료: %s", label, filepath)
                url_results.append({"url": url, "result": "성공"})
                return {
                    "success": True,
                    "filepath": str(filepath),
                    "error": None,
                    "url_results": url_results,
                }

            logger.warning("[%s] PDF 없음", label)
            url_results.append({"url": url, "result": "PDF 없음"})

        except (ConnectionError, Timeout) as exc:
            msg = "인터넷 연결 또는 서버 접속에 실패했습니다"
            logger.error("[%s] %s – %s: %s", label, msg, type(exc).__name__, exc)
            url_results.append({"url": url, "result": msg})
        except RequestException as exc:
            msg = f"요청 오류: {exc}"
            logger.error("[%s] %s – %s", label, msg, type(exc).__name__)
            url_results.append({"url": url, "result": msg})

    logger.info("두 경로 모두 PDF 없음 – 제품번호: %s", product_code)
    return {"success": False, "filepath": None, "error": None,
            "url_results": url_results}


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class MSDSApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MSDS PDF Downloader")
        self.resizable(False, False)
        self._build_ui()
        self._center_window(480, 300)

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}

        frm_code = ttk.Frame(self)
        frm_code.pack(fill="x", **pad)
        ttk.Label(frm_code, text="제품번호:", width=12, anchor="w").pack(side="left")
        self._code_var = tk.StringVar()
        self._code_entry = ttk.Entry(frm_code, textvariable=self._code_var, width=30)
        self._code_entry.pack(side="left", fill="x", expand=True)

        frm_path = ttk.Frame(self)
        frm_path.pack(fill="x", **pad)
        ttk.Label(frm_path, text="저장 경로:", width=12, anchor="w").pack(side="left")
        self._path_var = tk.StringVar()
        ttk.Entry(frm_path, textvariable=self._path_var,
                  state="readonly", width=26).pack(side="left", fill="x", expand=True)
        ttk.Button(frm_path, text="폴더 선택",
                   command=self._choose_folder).pack(side="left", padx=(6, 0))

        frm_btn = ttk.Frame(self)
        frm_btn.pack(fill="x", **pad)
        self._dl_btn = ttk.Button(frm_btn, text="다운로드",
                                  command=self._on_download)
        self._dl_btn.pack(side="right")

        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=12, pady=4)

        frm_status = ttk.LabelFrame(self, text="상태")
        frm_status.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self._status_var = tk.StringVar(value="대기 중")
        ttk.Label(frm_status, textvariable=self._status_var,
                  anchor="w", wraplength=430).pack(
            fill="both", expand=True, padx=8, pady=6
        )

    def _center_window(self, w: int, h: int):
        self.update_idletasks()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = (sw - w) // 2
        y = (sh - h) // 2
        self.geometry(f"{w}x{h}+{x}+{y}")

    def _choose_folder(self):
        folder = filedialog.askdirectory(title="저장 폴더 선택")
        if folder:
            self._path_var.set(folder)

    def _on_download(self):
        code = self._code_var.get().strip()
        save_path = self._path_var.get().strip()

        if not code:
            messagebox.showwarning("입력 오류", "제품번호를 입력해 주세요.")
            return
        if not save_path:
            messagebox.showwarning("입력 오류", "저장 경로를 선택해 주세요.")
            return

        logger.info("다운로드 시작 – 제품번호: %s / 저장경로: %s", code, save_path)
        self._set_busy(True)
        threading.Thread(
            target=self._download_worker,
            args=(code, save_path),
            daemon=True,
        ).start()

    def _download_worker(self, code: str, save_path: str):
        try:
            result = fetch_msds(
                product_code=code,
                save_folder=save_path,
                status_cb=lambda msg: self.after(0, self._set_status, msg),
            )
        except Exception as exc:
            logger.exception("예상치 못한 오류")
            self.after(0, self._on_unexpected_error, str(exc))
            return

        self.after(0, self._on_done, code, result)

    def _on_done(self, code: str, result: dict):
        self._set_busy(False)

        if result["success"]:
            filepath = result["filepath"]
            self._set_status(f"저장 완료\n{filepath}")
            logger.info("최종 성공 – %s", filepath)
            messagebox.showinfo(
                "다운로드 완료",
                f"MSDS 파일이 저장되었습니다.\n\n{filepath}",
            )

        elif result["error"]:
            self._set_status(f"오류 발생\n{result['error']}")
            logger.error("최종 실패 – %s", result["error"])
            messagebox.showerror("오류", result["error"])

        else:
            self._set_status("파일 없음")
            logger.info("최종 실패 – PDF 없음 (제품번호: %s)", code)
            messagebox.showwarning(
                "파일 없음",
                f"해당 제품번호의 MSDS 파일이 존재하지 않습니다.\n\n제품번호: {code}",
            )

    def _on_unexpected_error(self, msg: str):
        self._set_busy(False)
        self._set_status(f"오류 발생\n{msg}")
        messagebox.showerror("오류", f"파일 저장 중 오류가 발생했습니다.\n\n{msg}")

    def _set_status(self, text: str):
        self._status_var.set(text)

    def _set_busy(self, busy: bool):
        if busy:
            self._dl_btn.configure(state="disabled")
            self._set_status("처리 중…")
        else:
            self._dl_btn.configure(state="normal")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = MSDSApp()
    app.mainloop()
