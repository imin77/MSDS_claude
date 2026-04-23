import os
import sys
import logging
import threading
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import requests
from requests.exceptions import ConnectionError, Timeout, RequestException


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def get_base_dir() -> Path:
    """Return the directory next to the running script / frozen exe."""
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,*/*;q=0.8",
}

REQUEST_TIMEOUT = 30  # seconds


def _is_pdf_response(response: requests.Response) -> bool:
    """Return True when the response carries a valid PDF payload."""
    content_type = response.headers.get("Content-Type", "")
    if "application/pdf" in content_type:
        return True

    content_disp = response.headers.get("Content-Disposition", "")
    if ".pdf" in content_disp.lower():
        return True

    # Check magic bytes – read only first 5 bytes from streaming content
    chunk = next(response.iter_content(chunk_size=5), b"")
    if chunk.startswith(b"%PDF-"):
        return True

    return False


def _unique_filepath(folder: Path, product_code: str) -> Path:
    """Return a file path that does not already exist."""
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
    Try each URL in order and download the first PDF found.

    Returns a dict with keys: success (bool), filepath (str|None),
    error (str|None), url_results (list).
    """
    folder = Path(save_folder)
    url_results = []

    for idx, url_template in enumerate(BASE_URLS, start=1):
        url = url_template.format(code=product_code)
        label = "sigma" if idx == 1 else "sial"

        if status_cb:
            status_cb(f"{idx}차 경로 조회 중 ({label})…")
        logger.info("URL 요청 [%s]: %s", label, url)

        try:
            response = requests.get(
                url, headers=HEADERS, timeout=REQUEST_TIMEOUT, stream=True
            )

            if response.status_code != 200:
                msg = f"HTTP {response.status_code}"
                logger.warning("[%s] 실패 – %s", label, msg)
                url_results.append({"url": url, "result": msg})
                response.close()
                continue

            if not _is_pdf_response(response):
                logger.warning("[%s] 응답이 PDF가 아님", label)
                url_results.append({"url": url, "result": "PDF 아님"})
                response.close()
                continue

            # It's a valid PDF – now download it fully
            if status_cb:
                status_cb("다운로드 중…")

            filepath = _unique_filepath(folder, product_code)
            with open(filepath, "wb") as f:
                # The first 5 bytes were already consumed by _is_pdf_response
                # via iter_content; we need to re-fetch. Reset by streaming again.
                pass

            # Re-request because the first stream was partially consumed
            response.close()
            response = requests.get(
                url, headers=HEADERS, timeout=REQUEST_TIMEOUT, stream=True
            )
            with open(filepath, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            response.close()

            logger.info("[%s] 저장 완료: %s", label, filepath)
            url_results.append({"url": url, "result": "성공"})
            return {
                "success": True,
                "filepath": str(filepath),
                "error": None,
                "url_results": url_results,
            }

        except (ConnectionError, Timeout):
            msg = "연결 실패 또는 응답 시간 초과"
            logger.error("[%s] %s", label, msg)
            url_results.append({"url": url, "result": msg})
        except PermissionError:
            msg = "저장 경로에 쓰기 권한이 없습니다"
            logger.error("[%s] %s", label, msg)
            return {
                "success": False,
                "filepath": None,
                "error": msg,
                "url_results": url_results,
            }
        except OSError as exc:
            msg = f"파일 저장 중 오류: {exc}"
            logger.error("[%s] %s", label, msg)
            return {
                "success": False,
                "filepath": None,
                "error": msg,
                "url_results": url_results,
            }
        except RequestException as exc:
            msg = f"요청 오류: {exc}"
            logger.error("[%s] %s", label, msg)
            url_results.append({"url": url, "result": msg})

    logger.info("두 경로 모두 PDF 없음 – 제품번호: %s", product_code)
    return {
        "success": False,
        "filepath": None,
        "error": None,
        "url_results": url_results,
    }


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

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}

        # ── Product code row ──────────────────────────────────────────
        frm_code = ttk.Frame(self)
        frm_code.pack(fill="x", **pad)

        ttk.Label(frm_code, text="제품번호:", width=12, anchor="w").pack(side="left")
        self._code_var = tk.StringVar()
        self._code_entry = ttk.Entry(frm_code, textvariable=self._code_var, width=30)
        self._code_entry.pack(side="left", fill="x", expand=True)

        # ── Save path row ─────────────────────────────────────────────
        frm_path = ttk.Frame(self)
        frm_path.pack(fill="x", **pad)

        ttk.Label(frm_path, text="저장 경로:", width=12, anchor="w").pack(side="left")
        self._path_var = tk.StringVar()
        ttk.Entry(frm_path, textvariable=self._path_var,
                  state="readonly", width=26).pack(side="left", fill="x", expand=True)
        ttk.Button(frm_path, text="폴더 선택",
                   command=self._choose_folder).pack(side="left", padx=(6, 0))

        # ── Download button ───────────────────────────────────────────
        frm_btn = ttk.Frame(self)
        frm_btn.pack(fill="x", **pad)

        self._dl_btn = ttk.Button(frm_btn, text="다운로드",
                                  command=self._on_download)
        self._dl_btn.pack(side="right")

        # ── Status area ───────────────────────────────────────────────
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

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # Result handling (runs on main thread via after())
    # ------------------------------------------------------------------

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

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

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
