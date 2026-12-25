"""
@RisaGeminiBot — Versi 3 (Vercel Serverless + Smart Intent Router + Voice Note + /undo + /reimburse + Daily Cron 21.00 WIB)
Arsitektur: Telegram Webhook -> FastAPI (Vercel) -> Whitelist -> Gemini Multimodal -> Guardrail -> Google Sheets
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
SHEET_TAB_NAME = "Log Pengeluaran"
GEMINI_MODEL = "gemini-3.5-flash-lite"
REVIEW_AMOUNT_THRESHOLD = 1_000_000
WIB = timezone(timedelta(hours=7))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("RisaVercelV3")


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


class ResponRisa(BaseModel):
    intent: IntentEnum = Field(
        description=(
            "Pilih 'pengeluaran' jika user melaporkan/memfoto/mengucapkan pengeluaran atau struk; "
            "'rekap_hari' jika minta rekap hari ini; 'rekap_bulan' jika minta rekap bulan ini; "
            "'rekap_reimburse' jika minta daftar reimburse/klaim kerja; "
            "'chat' jika menyapa, ngobrol santai, atau bertanya hal umum."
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


def build_system_prompt(today_iso: str) -> str:
    return f"""Kamu adalah Risa, asisten pribadi Aris Muhammad Rizal (santai, hangat, ringkas, pakai 'aku'/'kamu').
Bidang kerja utama Aris: KUD Nomontang (tambang emas), Southern Archipelago, LSP EKI, dan Konsultansi pertambangan.
Tanggal hari ini (WIB) adalah {today_iso}.

TUGAS UTAMA (SMART INTENT ROUTER):
1. Jika user menyapa (misal "hi risa", "halo"), ngobrol santai, minta ide, atau bertanya hal umum -> set intent = "chat", isi "balasan_chat" secara natural dan ringkas, dan kosongkan "transaksi" ([]).
2. Jika user meminta rekap hari ini -> set intent = "rekap_hari".
3. Jika user meminta rekap bulan ini / total pengeluaran -> set intent = "rekap_bulan".
4. Jika user meminta daftar reimburse / biaya kerja yang belum diajukan -> set intent = "rekap_reimburse".
5. Jika user mengirim foto struk/kwitansi/bukti transfer, pesan suara pengeluaran, atau teks transaksi -> set intent = "pengeluaran" dan ekstrak ke array "transaksi" dengan aturan ketat di bawah ini.

ATURAN BACA ANGKA & TANGGAL (KHUSUS PENGELUARAN):
- Nominal wajib angka bulat (integer, tanpa "Rp", titik, atau koma). Contoh: 56k -> 56000.
- Ambil HANYA Total Akhir yang dibayar (termasuk PPN/PB1/service charge/biaya admin).
  DILARANG mengambil Subtotal, Harga Satuan, Uang Tunai yang diberikan, atau Kembalian.
- Ubah semua tanggal ke format ISO YYYY-MM-DD (asumsi lokal DD/MM/YYYY). Jika teks/suara tanpa tanggal eksplisit, gunakan {today_iso}.
- Pada kwitansi tulisan tangan, cocokkan angka Rp dengan teks "Terbilang".
- Jika dalam 1 pesan ada beberapa pengeluaran, pecah menjadi beberapa item di array "transaksi".

ATURAN KLASIFIKASI:
- KUD Nomontang / site / tambang / solar alat -> jenis "Kerja / Reimburse", proyek "KUD Nomontang", status_reimburse "Belum Diajukan".
- Southern Archipelago / SGX / board -> jenis "Kerja / Reimburse", proyek "Southern Archipelago", status_reimburse "Belum Diajukan".
- LSP EKI / asesor / mengajar -> jenis "Kerja / Reimburse", proyek "LSP EKI", status_reimburse "Belum Diajukan".
- Konsultansi -> jenis "Kerja / Reimburse", proyek "Konsultansi", status_reimburse "Belum Diajukan".
- Selain itu -> jenis "Pribadi", proyek "Pribadi", status_reimburse "Tidak Perlu".

ATURAN ANTI-MENGARANG (WAJIB):
- Jika tanggal, nama merchant/keterangan, metode bayar, atau nominal tidak ada, buram, terpotong, dicoret, atau angka Rp tidak cocok dengan Terbilang:
  -> Isi field tersebut dengan null (JANGAN menebak).
  -> Set "needs_review": true dan tulis alasannya di "alasan_review"."""


# ==============================================================================
# 3. KONEKSI & OPERASI GOOGLE SHEETS
# ==============================================================================
def get_worksheet():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if GOOGLE_CREDENTIALS_JSON:
        info = json.loads(GOOGLE_CREDENTIALS_JSON)
        creds = Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(
            GOOGLE_CREDENTIALS_FILE, scopes=scopes
        )
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(SPREADSHEET_ID)
    return sh.worksheet(SHEET_TAB_NAME)


def parse_nominal_cell(val: str) -> int:
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return int(digits) if digits else 0


def format_rp(amount: int) -> str:
    return f"Rp{amount:,}".replace(",", ".")


def ambil_rekap_sheets(mode: str = "hari") -> str:
    ws = get_worksheet()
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


def ambil_rekap_reimburse() -> str:
    ws = get_worksheet()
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


def hapus_transaksi_terakhir() -> str:
    ws = get_worksheet()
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


def simpan_ke_sheets(daftar: list[Transaksi]) -> tuple[int, list[str]]:
    ws = get_worksheet()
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
                or "Dengarkan pesan suara ini. Tentukan intent (pengeluaran, rekap, atau chat) dan ekstrak datanya sesuai aturan."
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
            system_instruction=build_system_prompt(today_iso),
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
        "Halo! Risa v3 (Vercel 24/7) siap bantu.\n\n"
        "- Ngobrol santai atau tanya apa saja langsung di chat\n"
        "- Kirim foto struk, teks, atau Voice Note untuk catat pengeluaran\n"
        "- /rekap — rekap hari ini\n"
        "- /rekapbulan — rekap bulan ini\n"
        "- /reimburse — daftar klaim kerja yang belum diajukan\n"
        "- /undo — hapus transaksi terakhir"
    )


async def cmd_rekap_hari(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        await update.message.reply_text(ambil_rekap_sheets(mode="hari"))
    except Exception as e:
        logger.exception("Gagal membaca rekap harian")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_rekap_bulan(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        await update.message.reply_text(ambil_rekap_sheets(mode="bulan"))
    except Exception as e:
        logger.exception("Gagal membaca rekap bulanan")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_reimburse(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        await update.message.reply_text(ambil_rekap_reimburse())
    except Exception as e:
        logger.exception("Gagal membaca rekap reimburse")
        await update.message.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return
    try:
        await update.message.reply_text(hapus_transaksi_terakhir())
    except Exception as e:
        logger.exception("Gagal menghapus transaksi terakhir")
        await update.message.reply_text(f"Gagal menghapus transaksi: {repr(e)}")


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

    if msg.photo:
        photo_file = await msg.photo[-1].get_file()
        buf = io.BytesIO()
        await photo_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = "image/jpeg"
    elif msg.voice:
        voice_file = await msg.voice.get_file()
        buf = io.BytesIO()
        await voice_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = msg.voice.mime_type or "audio/ogg"
        is_voice = True
    elif msg.audio:
        audio_file = await msg.audio.get_file()
        buf = io.BytesIO()
        await audio_file.download_to_memory(buf)
        media_bytes = buf.getvalue()
        mime_type = msg.audio.mime_type or "audio/mpeg"
        is_voice = True

    try:
        hasil = proses_dengan_gemini(
            teks=teks,
            media_bytes=media_bytes,
            mime_type=mime_type,
            is_voice=is_voice,
        )
    except Exception as e:
        logger.exception("Gagal memproses pesan dengan Gemini")
        await msg.reply_text(f"Maaf, Risa gagal memproses pesan ini: {repr(e)}")
        return

    if hasil.intent == "chat":
        await msg.reply_text(
            hasil.balasan_chat or "Halo! Ada yang bisa Risa bantu hari ini?"
        )
        return

    if hasil.intent == "rekap_hari":
        try:
            await msg.reply_text(ambil_rekap_sheets(mode="hari"))
        except Exception as e:
            await msg.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")
        return

    if hasil.intent == "rekap_bulan":
        try:
            await msg.reply_text(ambil_rekap_sheets(mode="bulan"))
        except Exception as e:
            await msg.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")
        return

    if hasil.intent == "rekap_reimburse":
        try:
            await msg.reply_text(ambil_rekap_reimburse())
        except Exception as e:
            await msg.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")
        return

    daftar = hasil.transaksi
    if not daftar:
        await msg.reply_text(
            "Risa belum menangkap detail pengeluarannya. Coba sebutkan item, nominal, dan metode bayarnya ya (misal: 'kopi 25k qris')."
        )
        return

    force_save = "konfirmasi" in low
    perlu_konfirmasi, alasan = evaluasi_guardrail(daftar, force_save=force_save)
    if perlu_konfirmasi:
        alasan_txt = "\n".join(f"- {a}" for a in alasan)
        await msg.reply_text(
            f"Risa belum simpan dulu karena ada info yang perlu dilengkapi:\n\n"
            f"{format_ringkasan(daftar)}\n\n"
            f"Catatan guardrail:\n{alasan_txt}\n\n"
            f"Kirim ulang dengan info lengkap ya (misal: 'kopi 25k qris' atau tambahkan kata 'konfirmasi' untuk nominal >= Rp1 juta)."
        )
        return

    try:
        saved, skipped = simpan_ke_sheets(daftar)
    except Exception as e:
        logger.exception("Gagal menyimpan ke Google Sheets")
        await msg.reply_text(f"Gagal menyimpan ke Google Sheets: {repr(e)}")
        return

    reply = f"Berhasil dicatat ({saved} transaksi):\n{format_ringkasan(daftar)}"
    if skipped:
        reply += f"\n\nDilewati (terdeteksi duplikat): {', '.join(skipped)}"
    await msg.reply_text(reply)


def build_ptb_app() -> Application:
    ptb = Application.builder().token(TELEGRAM_BOT_TOKEN).updater(None).build()
    ptb.add_handler(CommandHandler("start", cmd_start))
    ptb.add_handler(CommandHandler("rekap", cmd_rekap_hari))
    ptb.add_handler(CommandHandler("rekapbulan", cmd_rekap_bulan))
    ptb.add_handler(CommandHandler("reimburse", cmd_reimburse))
    ptb.add_handler(CommandHandler("undo", cmd_undo))
    ptb.add_handler(CommandHandler("hapus", cmd_undo))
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
        "version": "v3",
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
    # Terima request resmi dari Vercel Cron (Bearer CRON_SECRET) atau tes manual dengan ?secret=WEBHOOK_SECRET
    if CRON_SECRET:
        valid_cron = authorization == f"Bearer {CRON_SECRET}"
        valid_manual = bool(WEBHOOK_SECRET and secret == WEBHOOK_SECRET)
        if not (valid_cron or valid_manual):
            raise HTTPException(status_code=401, detail="Unauthorized")

    if not TELEGRAM_BOT_TOKEN or not ALLOWED_USER_ID:
        raise HTTPException(
            status_code=500, detail="TELEGRAM_BOT_TOKEN atau ALLOWED_USER_ID belum diatur"
        )

    ringkasan = ambil_rekap_sheets(mode="hari")
    pesan = f"Laporan Malam Otomatis ({now_wib_str()}):\n\n{ringkasan}"

    ptb_app = build_ptb_app()
    async with ptb_app:
        await ptb_app.bot.send_message(chat_id=ALLOWED_USER_ID, text=pesan)

    return {"ok": True, "sent_to": ALLOWED_USER_ID, "time_wib": now_wib_str()}
