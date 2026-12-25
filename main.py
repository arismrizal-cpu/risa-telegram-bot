"""
@RisaGeminiBot — Versi 4 (Vercel Serverless + Memori Obrolan + Catatan/To-Do List + Voice Note + Pengeluaran + Cron 21.00 WIB)
Arsitektur: Telegram Webhook -> FastAPI (Vercel) -> Whitelist -> Memori Sheets -> Gemini Multimodal -> Guardrail -> Google Sheets
"""

import io
import json
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

import gspread
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from google import genai
from google.genai import types
from google.oauth2.service_account import Credentials
from pydantic import BaseModel, Field
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==============================================================================
# 1. KONFIGURASI & INISIALISASI
# ==============================================================================
load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
ALLOWED_USER_ID = int(os.getenv("ALLOWED_USER_ID", "0"))
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
CRON_SECRET = os.getenv("CRON_SECRET", "")
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "")

SHEET_TAB_PENGELUARAN = "Log Pengeluaran"
SHEET_TAB_MEMORI = "Memori Chat"
SHEET_TAB_TUGAS = "Tugas & Catatan"

GEMINI_MODEL = "gemini-3.5-flash-lite"
REVIEW_AMOUNT_THRESHOLD = 1_000_000
MAX_MEMORY_TURNS = 10  # 10 pesan terakhir (5 pasang user-Risa) dikirim ke Gemini
MAX_MEMORY_ROWS = 120  # Batas baris log memori di Sheets agar tetap cepat
WIB = timezone(timedelta(hours=7))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("RisaVercelV4")


def today_wib_iso() -> str:
    return datetime.now(WIB).date().isoformat()


def now_wib_str() -> str:
    return datetime.now(WIB).strftime("%Y-%m-%d %H:%M WIB")


def get_genai_client() -> genai.Client:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY belum diatur.")
    return genai.Client(api_key=GEMINI_API_KEY)


# ==============================================================================
# 2. KONTRAK DATA (JSON SCHEMA VIA PYDANTIC)
# ==============================================================================
IntentEnum = Literal[
    "pengeluaran",
    "chat",
    "rekap_hari",
    "rekap_bulan",
    "rekap_reimburse",
    "tambah_tugas",
    "lihat_tugas",
    "selesai_tugas",
]
KategoriEnum = Literal[
    "Makan & Minum",
    "Transportasi & BBM",
    "Akomodasi & Perjalanan Dinas",
    "Operasional Lapangan",
    "Rumah Tangga & Tagihan",
    "Komunikasi & Internet",
    "Kesehatan",
    "Lain-lain",
]
JenisEnum = Literal["Pribadi", "Kerja / Reimburse"]
ProyekEnum = Literal[
    "Pribadi",
    "KUD Nomontang",
    "Southern Archipelago",
    "LSP EKI",
    "Konsultansi",
]
MetodeEnum = Literal[
    "Cash",
    "Transfer Bank",
    "QRIS",
    "Kartu Kredit / Debit",
    "E-Wallet",
]
ReimburseEnum = Literal["Tidak Perlu", "Belum Diajukan", "Sudah Diajukan", "Lunas"]
SumberEnum = Literal["Chat", "Foto Struk"]


class Transaksi(BaseModel):
    tanggal: Optional[str] = Field(
        default=None, description="Format ISO YYYY-MM-DD, atau null jika tidak terbaca."
    )
    keterangan: Optional[str] = Field(
        default=None, description="Nama merchant atau ringkasan pengeluaran."
    )
    kategori: KategoriEnum = Field(default="Lain-lain")
    jenis: JenisEnum = Field(default="Pribadi")
    proyek: ProyekEnum = Field(default="Pribadi")
    nominal: Optional[int] = Field(
        default=None, description="Total akhir yang dibayar dalam integer Rupiah."
    )
    metode_bayar: Optional[MetodeEnum] = Field(
        default=None, description="Metode bayar atau null jika tidak disebutkan."
    )
    status_reimburse: ReimburseEnum = Field(default="Tidak Perlu")
    sumber: SumberEnum = Field(default="Chat")
    catatan: Optional[str] = Field(default="")
    needs_review: bool = Field(
        default=False, description="True jika ada field ragu/buram/kurang."
    )
    alasan_review: Optional[str] = Field(default=None)


class TugasItem(BaseModel):
    judul: str = Field(description="Ringkasan tugas atau catatan yang perlu diingat.")
    proyek: ProyekEnum = Field(default="Pribadi")
    tenggat: Optional[str] = Field(
        default=None,
        description="Format ISO YYYY-MM-DD jika user menyebut jadwal/tenggat (misal besok/tanggal tertentu), atau null jika tidak ada.",
    )


class ResponRisa(BaseModel):
    intent: IntentEnum = Field(
        description=(
            "'pengeluaran' jika melaporkan/memfoto/mengucapkan pengeluaran atau struk; "
            "'rekap_hari' jika minta rekap pengeluaran hari ini; "
            "'rekap_bulan' jika minta rekap pengeluaran bulan ini; "
            "'rekap_reimburse' jika minta daftar reimburse/klaim kerja; "
            "'tambah_tugas' jika user meminta mencatat tugas, to-do, pengingat, atau catatan kerja/pribadi; "
            "'lihat_tugas' jika user menanyakan daftar tugas/catatan yang belum selesai; "
            "'selesai_tugas' jika user menyatakan suatu tugas sudah selesai/beres; "
            "'chat' jika menyapa, ngobrol santai, melanjutkan diskusi sebelumnya, atau bertanya hal umum."
        )
    )
    balasan_chat: Optional[str] = Field(
        default=None,
        description="Diisi HANYA jika intent == 'chat'. Jawaban santai, hangat, ringkas dalam bahasa Indonesia sebagai Risa.",
    )
    transaksi: list[Transaksi] = Field(
        default_factory=list,
        description="Diisi HANYA jika intent == 'pengeluaran'.",
    )
    tugas_baru: list[TugasItem] = Field(
        default_factory=list,
        description="Diisi HANYA jika intent == 'tambah_tugas'.",
    )
    selesai_tugas_id: Optional[int] = Field(
        default=None,
        description="Diisi HANYA jika intent == 'selesai_tugas': nomor ID tugas dari daftar tugas aktif yang dimaksud user.",
    )


def build_system_prompt(
    today_iso: str, riwayat_chat: str, daftar_tugas_aktif: str
) -> str:
    return f"""Kamu adalah Risa, asisten pribadi Aris Muhammad Rizal (santai, hangat, ringkas, pakai 'aku'/'kamu').
Bidang kerja utama Aris: KUD Nomontang (tambang emas), Southern Archipelago, LSP EKI, dan Konsultansi pertambangan.
Tanggal hari ini (WIB) adalah {today_iso}.

RIWAYAT OBROLAN TERAKHIR (Gunakan agar nyambung dengan konteks sebelumnya):
{riwayat_chat or "(Belum ada riwayat obrolan sebelumnya)"}

DAFTAR TUGAS & CATATAN AKTIF SAAT INI:
{daftar_tugas_aktif or "(Belum ada tugas aktif)"}

TUGAS UTAMA (SMART INTENT ROUTER):
1. Menyapa, ngobrol santai, diskusi lanjutan dari riwayat obrolan, atau bertanya hal umum -> intent = "chat", isi "balasan_chat" secara natural & ringkas.
2. Minta rekap pengeluaran hari ini -> intent = "rekap_hari".
3. Minta rekap pengeluaran bulan ini / total pengeluaran -> intent = "rekap_bulan".
4. Minta daftar reimburse / biaya kerja yang belum diajukan -> intent = "rekap_reimburse".
5. Minta mencatat tugas, to-do, follow-up, pengingat, atau catatan cepat -> intent = "tambah_tugas", isi array "tugas_baru".
   (Jika user bilang "besok", hitung tanggal besok berdasarkan {today_iso}.)
6. Minta melihat daftar tugas / catatan aktif -> intent = "lihat_tugas".
7. Menyatakan suatu tugas sudah selesai/beres/kelar -> intent = "selesai_tugas", cocokkan dengan daftar tugas aktif di atas dan isi "selesai_tugas_id" (integer ID).
8. Mengirim foto struk/kwitansi/bukti transfer, pesan suara pengeluaran, atau teks transaksi -> intent = "pengeluaran", isi array "transaksi" sesuai aturan ketat di bawah.

ATURAN BACA ANGKA & TANGGAL (KHUSUS PENGELUARAN):
- Nominal wajib angka bulat (integer, tanpa "Rp", titik, atau koma). Contoh: 56k -> 56000.
- Ambil HANYA Total Akhir yang dibayar (termasuk PPN/PB1/service charge/biaya admin).
  DILARANG mengambil Subtotal, Harga Satuan, Uang Tunai yang diberikan, atau Kembalian.
- Ubah semua tanggal ke format ISO YYYY-MM-DD (asumsi lokal DD/MM/YYYY). Jika teks/suara tanpa tanggal eksplisit, gunakan {today_iso}.
- Pada kwitansi tulisan tangan, cocokkan angka Rp dengan teks "Terbilang".
- Jika dalam 1 pesan ada beberapa pengeluaran, pecah menjadi beberapa item di array "transaksi".

ATURAN KLASIFIKASI PROYEK (PENGELUARAN & TUGAS):
- KUD Nomontang / site / tambang / solar alat / RKAB -> proyek "KUD Nomontang" (untuk pengeluaran: jenis "Kerja / Reimburse", status_reimburse "Belum Diajukan").
- Southern Archipelago / SGX / board -> proyek "Southern Archipelago" (pengeluaran: jenis "Kerja / Reimburse", status_reimburse "Belum Diajukan").
- LSP EKI / asesor / mengajar -> proyek "LSP EKI" (pengeluaran: jenis "Kerja / Reimburse", status_reimburse "Belum Diajukan").
- Konsultansi -> proyek "Konsultansi" (pengeluaran: jenis "Kerja / Reimburse", status_reimburse "Belum Diajukan").
- Selain itu -> proyek "Pribadi" (pengeluaran: jenis "Pribadi", status_reimburse "Tidak Perlu").

ATURAN ANTI-MENGARANG (WAJIB UNTUK PENGELUARAN):
- Jika tanggal, nama merchant/keterangan, metode bayar, atau nominal tidak ada, buram, terpotong, dicoret, atau angka Rp tidak cocok dengan Terbilang:
  -> Isi field tersebut dengan null (JANGAN menebak).
  -> Set "needs_review": true dan tulis alasannya di "alasan_review"."""


# ==============================================================================
# 3. KONEKSI & OPERASI GOOGLE SHEETS (PENGELUARAN, MEMORI CHAT, TUGAS)
# ==============================================================================
def get_spreadsheet():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if GOOGLE_CREDENTIALS_JSON:
        info = json.loads(GOOGLE_CREDENTIALS_JSON)
        creds = Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(
            GOOGLE_CREDENTIALS_FILE, scopes=scopes
        )
    gc = gspread.authorize(creds)
    return gc.open_by_key(SPREADSHEET_ID)


def get_or_create_worksheet(sh, title: str, headers: list[str]):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=title, rows=300, cols=max(len(headers), 6))
        ws.append_row(headers)
        return ws


def parse_nominal_cell(val: str) -> int:
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return int(digits) if digits else 0


def format_rp(amount: int) -> str:
    return f"Rp{amount:,}".replace(",", ".")


# --- A. MEMORI OBROLAN ---
def ambil_memori_chat(sh, limit: int = MAX_MEMORY_TURNS) -> str:
    ws = get_or_create_worksheet(sh, SHEET_TAB_MEMORI, ["Waktu WIB", "Role", "Pesan"])
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return ""
    recent = rows[1:][-limit:]
    lines = []
    for r in recent:
        if len(r) >= 3 and r[2].strip():
            role = "Aris" if r[1].strip().lower() == "user" else "Risa"
            lines.append(f"[{r[0]}] {role}: {r[2]}")
    return "\n".join(lines)


def simpan_memori_chat(sh, user_text: str, bot_reply: str) -> None:
    ws = get_or_create_worksheet(sh, SHEET_TAB_MEMORI, ["Waktu WIB", "Role", "Pesan"])
    ts = now_wib_str()
    u_clean = (user_text or "").strip()[:1200]
    b_clean = (bot_reply or "").strip()[:1200]
    new_rows = []
    if u_clean:
        new_rows.append([ts, "user", u_clean])
    if b_clean:
        new_rows.append([ts, "risa", b_clean])
    if new_rows:
        ws.append_rows(new_rows, value_input_option="RAW")

    # Jaga ukuran tab memori tetap ringkas agar pembacaan selalu cepat
    all_vals = ws.col_values(1)
    if len(all_vals) > MAX_MEMORY_ROWS + 1:
        excess = len(all_vals) - (MAX_MEMORY_ROWS + 1)
        ws.delete_rows(2, 1 + excess)


def reset_memori_chat(sh) -> str:
    ws = get_or_create_worksheet(sh, SHEET_TAB_MEMORI, ["Waktu WIB", "Role", "Pesan"])
    ws.clear()
    ws.append_row(["Waktu WIB", "Role", "Pesan"])
    return "Memori obrolan sudah dibersihkan. Kita mulai dari awal lagi ya!"


# --- B. CATATAN & TO-DO LIST ---
TUGAS_HEADERS = [
    "ID",
    "Tanggal Dibuat",
    "Judul / Isi",
    "Proyek / Kategori",
    "Tenggat",
    "Status",
]


def ambil_tugas_aktif_mentah(sh) -> list[dict]:
    ws = get_or_create_worksheet(sh, SHEET_TAB_TUGAS, TUGAS_HEADERS)
    rows = ws.get_all_values()
    aktif = []
    for idx, r in enumerate(rows[1:], start=2):
        if len(r) < 6 or not r[0].strip():
            continue
        if r[5].strip().lower() == "aktif":
            aktif.append(
                {
                    "row": idx,
                    "id": int(r[0]) if r[0].isdigit() else idx - 1,
                    "dibuat": r[1].strip(),
                    "judul": r[2].strip(),
                    "proyek": r[3].strip(),
                    "tenggat": r[4].strip(),
                    "status": r[5].strip(),
                }
            )
    return aktif


def format_daftar_tugas(aktif: list[dict], untuk_prompt: bool = False) -> str:
    if not aktif:
        return "" if untuk_prompt else "Tidak ada tugas/catatan aktif saat ini."

    today_iso = today_wib_iso()
    lines = [] if untuk_prompt else ["Daftar Tugas & Catatan Aktif:", ""]
    for t in aktif:
        tenggat_str = ""
        if t["tenggat"]:
            if t["tenggat"] < today_iso:
                tenggat_str = f" | LEWAT TENGGAT ({t['tenggat']})"
            elif t["tenggat"] == today_iso:
                tenggat_str = f" | HARI INI ({t['tenggat']})"
            else:
                tenggat_str = f" | Tenggat: {t['tenggat']}"
        lines.append(f"#{t['id']} [{t['proyek']}] {t['judul']}{tenggat_str}")

    if not untuk_prompt:
        lines.append("")
        lines.append("Ketik '/selesai <nomor>' atau bilang 'tugas nomor X selesai' untuk menandai beres.")
    return "\n".join(lines)


def tambah_tugas_ke_sheets(sh, items: list[TugasItem]) -> str:
    ws = get_or_create_worksheet(sh, SHEET_TAB_TUGAS, TUGAS_HEADERS)
    col_id = ws.col_values(1)
    max_id = 0
    for val in col_id[1:]:
        if val.strip().isdigit():
            max_id = max(max_id, int(val.strip()))

    today_iso = today_wib_iso()
    rows_to_add = []
    lines = ["Tugas/catatan berhasil disimpan:", ""]

    for item in items:
        max_id += 1
        tenggat = item.tenggat or ""
        rows_to_add.append(
            [max_id, today_iso, item.judul, item.proyek, tenggat, "Aktif"]
        )
        t_info = f" (Tenggat: {tenggat})" if tenggat else ""
        lines.append(f"#{max_id} [{item.proyek}] {item.judul}{t_info}")

    ws.append_rows(rows_to_add, value_input_option="RAW")
    return "\n".join(lines)


def tandai_tugas_selesai(sh, task_id: int) -> str:
    ws = get_or_create_worksheet(sh, SHEET_TAB_TUGAS, TUGAS_HEADERS)
    rows = ws.get_all_values()
    for idx, r in enumerate(rows[1:], start=2):
        if len(r) >= 6 and r[0].strip() == str(task_id):
            if r[5].strip().lower() == "selesai":
                return f"Tugas #{task_id} ({r[2]}) memang sudah berstatus Selesai."
            ws.update_acell(f"F{idx}", "Selesai")
            return f"Mantap! Tugas #{task_id} ditandai Selesai:\n[{r[3]}] {r[2]}"
    return f"Tugas dengan nomor #{task_id} tidak ditemukan. Ketik /tugas untuk cek daftar nomor aktif."


# --- C. PENGELUARAN & REIMBURSE ---
def ambil_rekap_sheets(sh, mode: str = "hari") -> str:
    ws = sh.worksheet(SHEET_TAB_PENGELUARAN)
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return "Belum ada transaksi yang tercatat di Google Sheets."

    today_iso = today_wib_iso()
    this_month = today_iso[:7]

    matched = []
    total = 0
    total_pribadi = 0
    total_kerja = 0

    for r in rows[1:]:
        if len(r) < 8 or not r[0].strip():
            continue
        tgl = r[0].strip()
        ket = r[2].strip()
        kat = r[3].strip()
        jenis = r[4].strip()
        proyek = r[5].strip()
        nom = parse_nominal_cell(r[6])
        metode = r[7].strip()

        if mode == "hari" and tgl != today_iso:
            continue
        if mode == "bulan" and not tgl.startswith(this_month):
            continue

        matched.append((tgl, ket, nom, metode, jenis, proyek, kat))
        total += nom
        if jenis.lower().startswith("kerja"):
            total_kerja += nom
        else:
            total_pribadi += nom

    label = f"Hari Ini ({today_iso})" if mode == "hari" else f"Bulan Ini ({this_month})"
    if not matched:
        return f"Belum ada transaksi tercatat untuk {label}."

    lines = [f"Rekap Pengeluaran {label}:", ""]
    for i, (tgl, ket, nom, metode, jenis, proyek, kat) in enumerate(matched, start=1):
        prefix = f"[{tgl}] " if mode == "bulan" else ""
        lines.append(f"{i}. {prefix}{ket} — {format_rp(nom)} ({metode} | {proyek})")

    lines.append("")
    lines.append(f"Total: {format_rp(total)} ({len(matched)} transaksi)")
    lines.append(f"- Pribadi: {format_rp(total_pribadi)}")
    lines.append(f"- Kerja / Reimburse: {format_rp(total_kerja)}")
    return "\n".join(lines)


def ambil_rekap_reimburse(sh) -> str:
    ws = sh.worksheet(SHEET_TAB_PENGELUARAN)
    rows = ws.get_all_values()
    if len(rows) <= 1:
        return "Belum ada transaksi reimburse yang tercatat."

    by_proyek: dict[str, list[tuple[str, str, int, str]]] = defaultdict(list)
    grand_total = 0
    count = 0

    for r in rows[1:]:
        if len(r) < 9 or not r[0].strip():
            continue
        tgl = r[0].strip()
        ket = r[2].strip()
        jenis = r[4].strip()
        proyek = r[5].strip() or "Lainnya"
        nom = parse_nominal_cell(r[6])
        metode = r[7].strip()
        status = r[8].strip()

        if jenis.lower().startswith("kerja") and status.lower() == "belum diajukan":
            by_proyek[proyek].append((tgl, ket, nom, metode))
            grand_total += nom
            count += 1

    if count == 0:
        return "Semua pengeluaran Kerja / Reimburse sudah beres (tidak ada yang berstatus Belum Diajukan)."

    lines = ["Daftar Reimburse Belum Diajukan:", ""]
    for proyek, items in by_proyek.items():
        subtotal = sum(x[2] for x in items)
        lines.append(f"{proyek} — Subtotal {format_rp(subtotal)}")
        for tgl, ket, nom, metode in items:
            lines.append(f"  - [{tgl}] {ket}: {format_rp(nom)} ({metode})")
        lines.append("")

    lines.append(f"Total Siap Diajukan: {format_rp(grand_total)} ({count} transaksi)")
    return "\n".join(lines)


def hapus_transaksi_terakhir(sh) -> str:
    ws = sh.worksheet(SHEET_TAB_PENGELUARAN)
    col_a = ws.col_values(1)
    last_row = len(col_a)
    if last_row <= 1:
        return "Belum ada transaksi yang bisa dihapus."

    row_vals = ws.row_values(last_row)
    tgl = row_vals[0] if len(row_vals) > 0 else "-"
    ket = row_vals[2] if len(row_vals) > 2 else "-"
    proyek = row_vals[5] if len(row_vals) > 5 else "-"
    nom = format_rp(parse_nominal_cell(row_vals[6])) if len(row_vals) > 6 else "Rp0"

    # Kosongkan kolom A dan C:K saja agar rumus otomatis Bulan di kolom B tetap aman
    ws.update_acell(f"A{last_row}", "")
    ws.update(range_name=f"C{last_row}:K{last_row}", values=[[""] * 9])
    return (
        f"Transaksi terakhir di baris {last_row} berhasil dihapus:\n"
        f"[{tgl}] {ket} — {nom} ({proyek})"
    )


def cek_duplikat(ws, trx: Transaksi) -> bool:
    rows = ws.get_all_values()
    recent = rows[-20:] if len(rows) > 1 else []
    target_ket = (trx.keterangan or "").strip().lower()
    for r in recent[1:] if len(rows) <= 20 else recent:
        if len(r) < 7:
            continue
        r_tgl = r[0].strip()
        r_ket = r[2].strip().lower()
        r_nom_clean = "".join(ch for ch in r[6] if ch.isdigit())
        if (
            r_tgl == (trx.tanggal or "")
            and r_ket == target_ket
            and r_nom_clean == str(trx.nominal or "")
        ):
            return True
    return False


def simpan_ke_sheets(sh, daftar: list[Transaksi]) -> tuple[int, list[str]]:
    ws = sh.worksheet(SHEET_TAB_PENGELUARAN)
    col_a = ws.col_values(1)
    next_row = len(col_a) + 1
    if next_row < 2:
        next_row = 2

    saved = 0
    skipped = []

    for trx in daftar:
        if cek_duplikat(ws, trx):
            skipped.append(f"{trx.keterangan} ({format_rp(trx.nominal or 0)})")
            continue

        ws.update_acell(f"A{next_row}", trx.tanggal or today_wib_iso())
        row_c_to_k = [
            trx.keterangan or "-",
            trx.kategori,
            trx.jenis,
            trx.proyek,
            trx.nominal or 0,
            trx.metode_bayar or "Cash",
            trx.status_reimburse,
            trx.sumber,
            trx.catatan or "",
        ]
        ws.update(range_name=f"C{next_row}:K{next_row}", values=[row_c_to_k])
        next_row += 1
        saved += 1

    return saved, skipped


# ==============================================================================
# 4. SMART INTENT ROUTER + EKSTRAKSI MULTIMODAL (TEKS / FOTO / VOICE NOTE)
# ==============================================================================
def proses_dengan_gemini(
    riwayat_chat: str,
    daftar_tugas_aktif: str,
    teks: Optional[str] = None,
    media_bytes: Optional[bytes] = None,
    mime_type: str = "image/jpeg",
    is_voice: bool = False,
) -> ResponRisa:
    client = get_genai_client()
    today_iso = today_wib_iso()
    contents = []

    if media_bytes:
        contents.append(types.Part.from_bytes(data=media_bytes, mime_type=mime_type))
        if is_voice:
            contents.append(
                teks
                or "Dengarkan pesan suara ini. Tentukan intent (pengeluaran, tambah_tugas, lihat_tugas, selesai_tugas, rekap, atau chat) dan ekstrak datanya sesuai aturan."
            )
        else:
            contents.append(
                teks
                or "Lihat foto ini. Jika struk/kwitansi/bukti transfer, ekstrak pengeluaran dengan ketat; jika bukan, jawab sebagai chat."
            )
    else:
        contents.append(teks or "")

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(
                today_iso, riwayat_chat, daftar_tugas_aktif
            ),
            response_mime_type="application/json",
            response_schema=ResponRisa,
            temperature=0.2,
        ),
    )

    parsed = ResponRisa.model_validate_json(response.text)
    if parsed.intent == "pengeluaran":
        sumber_aktual: SumberEnum = (
            "Foto Struk" if (media_bytes and not is_voice) else "Chat"
        )
        for item in parsed.transaksi:
            item.sumber = sumber_aktual
            if is_voice:
                note = (item.catatan or "").strip()
                item.catatan = f"[Voice Note] {note}".strip()
    return parsed


def evaluasi_guardrail(
    daftar: list[Transaksi], force_save: bool = False
) -> tuple[bool, list[str]]:
    alasan = []
    for idx, trx in enumerate(daftar, start=1):
        if trx.needs_review and trx.alasan_review:
            alasan.append(f"Item {idx}: {trx.alasan_review}")
        if not trx.nominal or trx.nominal <= 0:
            alasan.append(f"Item {idx}: nominal kosong/tidak valid.")
        if not trx.metode_bayar:
            alasan.append(f"Item {idx}: metode bayar belum disebutkan.")
        if not force_save and trx.nominal and trx.nominal >= REVIEW_AMOUNT_THRESHOLD:
            alasan.append(
                f"Item {idx}: nominal besar ({format_rp(trx.nominal)}), tambahkan kata 'konfirmasi' untuk menyimpan."
            )
    return (len(alasan) > 0), alasan


def format_ringkasan(daftar: list[Transaksi]) -> str:
    lines = []
    for i, t in enumerate(daftar, start=1):
        nom = format_rp(t.nominal) if t.nominal else "BELUM JELAS"
        lines.append(
            f"{i}. {t.keterangan or '(tanpa nama)'} — {nom}\n"
            f"   Tgl: {t.tanggal or '?'} | Kategori: {t.kategori} | "
            f"{t.jenis} ({t.proyek}) | Bayar: {t.metode_bayar or '?'}"
        )
    return "\n".join(lines)


# ==============================================================================
# 5. HANDLER TELEGRAM
# ==============================================================================
def is_authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ALLOWED_USER_ID)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    await update.message.reply_text(
        "Halo! Risa v4 (Vercel 24/7 + Memori + Tugas) siap bantu.\n\n"
        "- Ngobrol santai atau lanjutkan diskusi sebelumnya (aku ingat 10 pesan terakhir)\n"
        "- Kirim foto struk, teks, atau Voice Note untuk catat pengeluaran / tugas\n"
        "- /rekap — rekap pengeluaran hari ini\n"
        "- /rekapbulan — rekap pengeluaran bulan ini\n"
        "- /reimburse — daftar klaim kerja yang belum diajukan\n"
        "- /undo — hapus transaksi terakhir\n"
        "- /tugas — lihat daftar tugas & catatan aktif\n"
        "- /selesai <nomor> — tandai tugas selesai\n"
        "- /resetmemori — bersihkan memori obrolan"
    )


async def cmd_rekap_hari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(ambil_rekap_sheets(sh, mode="hari"))
    except Exception as e:
        logger.exception("Gagal membaca rekap harian")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_rekap_bulan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(ambil_rekap_sheets(sh, mode="bulan"))
    except Exception as e:
        logger.exception("Gagal membaca rekap bulanan")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_reimburse(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(ambil_rekap_reimburse(sh))
    except Exception as e:
        logger.exception("Gagal membaca rekap reimburse")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(hapus_transaksi_terakhir(sh))
    except Exception as e:
        logger.exception("Gagal menghapus transaksi terakhir")
        await update.message.reply_text(f"Gagal menghapus transaksi: {repr(e)}")


async def cmd_tugas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        aktif = ambil_tugas_aktif_mentah(sh)
        await update.message.reply_text(format_daftar_tugas(aktif, untuk_prompt=False))
    except Exception as e:
        logger.exception("Gagal membaca daftar tugas")
        await update.message.reply_text(f"Gagal membaca daftar tugas: {repr(e)}")


async def cmd_selesai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    args = context.args or []
    if not args or not args[0].lstrip("#").isdigit():
        await update.message.reply_text("Format: /selesai <nomor_tugas>, misal: /selesai 1")
        return
    task_id = int(args[0].lstrip("#"))
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(tandai_tugas_selesai(sh, task_id))
    except Exception as e:
        logger.exception("Gagal menandai tugas selesai")
        await update.message.reply_text(f"Gagal memperbarui tugas: {repr(e)}")


async def cmd_reset_memori(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        sh = get_spreadsheet()
        await update.message.reply_text(reset_memori_chat(sh))
    except Exception as e:
        logger.exception("Gagal mereset memori")
        await update.message.reply_text(f"Gagal mereset memori: {repr(e)}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return

    msg = update.message
    teks = (msg.text or msg.caption or "").strip()
    low = teks.lower()

    media_bytes = None
    mime_type = "image/jpeg"
    is_voice = False
    user_log_label = teks

    if msg.photo:
        photo_file = await msg.photo[-1].get_file()
        buf = io.BytesIO()
        await photo_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = "image/jpeg"
        user_log_label = f"[Foto] {teks}".strip()
    elif msg.voice:
        voice_file = await msg.voice.get_file()
        buf = io.BytesIO()
        await voice_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = msg.voice.mime_type or "audio/ogg"
        is_voice = True
        user_log_label = f"[Voice Note] {teks}".strip()
    elif msg.audio:
        audio_file = await msg.audio.get_file()
        buf = io.BytesIO()
        await audio_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = msg.audio.mime_type or "audio/mpeg"
        is_voice = True
        user_log_label = f"[Audio] {teks}".strip()

    try:
        sh = get_spreadsheet()
        riwayat_chat = ambil_memori_chat(sh, limit=MAX_MEMORY_TURNS)
        tugas_aktif = ambil_tugas_aktif_mentah(sh)
        tugas_prompt = format_daftar_tugas(tugas_aktif, untuk_prompt=True)
    except Exception as e:
        logger.exception("Gagal membaca konteks dari Google Sheets")
        await msg.reply_text(f"Gagal terhubung ke Google Sheets: {repr(e)}")
        return

    try:
        hasil = proses_dengan_gemini(
            riwayat_chat=riwayat_chat,
            daftar_tugas_aktif=tugas_prompt,
            teks=teks,
            media_bytes=media_bytes,
            mime_type=mime_type,
            is_voice=is_voice,
        )
    except Exception as e:
        logger.exception("Gagal memproses pesan dengan Gemini")
        await msg.reply_text(f"Maaf, Risa gagal memproses pesan ini: {repr(e)}")
        return

    reply_text = ""

    if hasil.intent == "chat":
        reply_text = hasil.balasan_chat or "Halo! Ada yang bisa Risa bantu hari ini?"

    elif hasil.intent == "rekap_hari":
        reply_text = ambil_rekap_sheets(sh, mode="hari")

    elif hasil.intent == "rekap_bulan":
        reply_text = ambil_rekap_sheets(sh, mode="bulan")

    elif hasil.intent == "rekap_reimburse":
        reply_text = ambil_rekap_reimburse(sh)

    elif hasil.intent == "lihat_tugas":
        reply_text = format_daftar_tugas(tugas_aktif, untuk_prompt=False)

    elif hasil.intent == "tambah_tugas":
        if not hasil.tugas_baru:
            reply_text = "Risa belum menangkap isi tugas/catatannya. Coba sebutkan hal yang ingin dicatat ya."
        else:
            reply_text = tambah_tugas_ke_sheets(sh, hasil.tugas_baru)

    elif hasil.intent == "selesai_tugas":
        if not hasil.selesai_tugas_id:
            reply_text = "Tugas nomor berapa yang sudah selesai? Ketik /tugas untuk cek nomornya ya."
        else:
            reply_text = tandai_tugas_selesai(sh, hasil.selesai_tugas_id)

    else:  # intent == "pengeluaran"
        daftar = hasil.transaksi
        if not daftar:
            reply_text = (
                "Risa belum menangkap detail pengeluarannya. Coba sebutkan item, nominal, dan metode bayarnya ya "
                "(misal: 'kopi 25k qris')."
            )
        else:
            force_save = "konfirmasi" in low
            perlu_konfirmasi, alasan = evaluasi_guardrail(daftar, force_save=force_save)
            if perlu_konfirmasi:
                alasan_txt = "\n".join(f"- {a}" for a in alasan)
                reply_text = (
                    f"Risa belum simpan dulu karena ada info yang perlu dilengkapi:\n\n"
                    f"{format_ringkasan(daftar)}\n\n"
                    f"Catatan guardrail:\n{alasan_txt}\n\n"
                    f"Kirim ulang dengan info lengkap ya (misal: 'kopi 25k qris' atau tambahkan kata 'konfirmasi' untuk nominal >= Rp1 juta)."
                )
            else:
                saved, skipped = simpan_ke_sheets(sh, daftar)
                reply_text = f"Berhasil dicatat ({saved} transaksi):\n{format_ringkasan(daftar)}"
                if skipped:
                    reply_text += f"\n\nDilewati (terdeteksi duplikat): {', '.join(skipped)}"

    await msg.reply_text(reply_text)

    # Simpan riwayat obrolan ke tab Memori Chat agar percakapan berikutnya tetap nyambung
    try:
        simpan_memori_chat(sh, user_log_label, reply_text)
    except Exception:
        logger.exception("Gagal menyimpan memori chat (non-fatal)")


def build_ptb_app() -> Application:
    ptb = Application.builder().token(TELEGRAM_BOT_TOKEN).updater(None).build()
    ptb.add_handler(CommandHandler("start", cmd_start))
    ptb.add_handler(CommandHandler("rekap", cmd_rekap_hari))
    ptb.add_handler(CommandHandler("rekapbulan", cmd_rekap_bulan))
    ptb.add_handler(CommandHandler("reimburse", cmd_reimburse))
    ptb.add_handler(CommandHandler("undo", cmd_undo))
    ptb.add_handler(CommandHandler("hapus", cmd_undo))
    ptb.add_handler(CommandHandler("tugas", cmd_tugas))
    ptb.add_handler(CommandHandler("todo", cmd_tugas))
    ptb.add_handler(CommandHandler("selesai", cmd_selesai))
    ptb.add_handler(CommandHandler("done", cmd_selesai))
    ptb.add_handler(CommandHandler("resetmemori", cmd_reset_memori))
    ptb.add_handler(
        MessageHandler(
            (filters.TEXT | filters.PHOTO | filters.VOICE | filters.AUDIO)
            & ~filters.COMMAND,
            handle_message,
        )
    )
    return ptb


# ==============================================================================
# 6. FASTAPI WEBHOOK & VERCEL CRON SERVER
# ==============================================================================
app = FastAPI()


@app.get("/")
async def healthcheck():
    return {
        "status": "ok",
        "bot": "RisaGeminiBot",
        "version": "v4",
        "host": "vercel",
        "time_wib": now_wib_str(),
    }


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN belum diatur")

    data = await request.json()
    ptb_app = build_ptb_app()
    async with ptb_app:
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.process_update(update)
    return {"ok": True}


@app.get("/api/cron/daily-rekap")
async def cron_daily_rekap(
    authorization: Optional[str] = Header(default=None),
    secret: Optional[str] = Query(default=None),
):
    if CRON_SECRET:
        valid_cron = authorization == f"Bearer {CRON_SECRET}"
        valid_manual = bool(WEBHOOK_SECRET and secret == WEBHOOK_SECRET)
        if not (valid_cron or valid_manual):
            raise HTTPException(status_code=401, detail="Unauthorized")

    if not TELEGRAM_BOT_TOKEN or not ALLOWED_USER_ID:
        raise HTTPException(
            status_code=500, detail="TELEGRAM_BOT_TOKEN atau ALLOWED_USER_ID belum diatur"
        )

    sh = get_spreadsheet()
    rekap_keuangan = ambil_rekap_sheets(sh, mode="hari")
    tugas_aktif = ambil_tugas_aktif_mentah(sh)
    daftar_tugas = format_daftar_tugas(tugas_aktif, untuk_prompt=False)

    pesan = (
        f"Laporan Malam Otomatis ({now_wib_str()})\n\n"
        f"{rekap_keuangan}\n\n"
        f"{daftar_tugas}"
    )

    ptb_app = build_ptb_app()
    async with ptb_app:
        await ptb_app.bot.send_message(chat_id=ALLOWED_USER_ID, text=pesan)

    return {
        "ok": True,
        "sent_to": ALLOWED_USER_ID,
        "active_tasks": len(tugas_aktif),
        "time_wib": now_wib_str(),
    }
