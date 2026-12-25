"""
@RisaGeminiBot — Versi Google Cloud Run (Webhook 24/7)
Arsitektur: Telegram Webhook -> FastAPI (Cloud Run) -> Whitelist -> Gemini API -> Guardrail -> Google Sheets
"""

import io
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Literal, Optional

import gspread
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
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
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
GOOGLE_CREDENTIALS_JSON = os.getenv("GOOGLE_CREDENTIALS_JSON", "")
SHEET_TAB_NAME = "Log Pengeluaran"
GEMINI_MODEL = "gemini-3.5-flash-lite"
REVIEW_AMOUNT_THRESHOLD = 1_000_000

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("RisaCloudRun")

genai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


# ==============================================================================
# 2. KONTRAK DATA (JSON SCHEMA VIA PYDANTIC)
# ==============================================================================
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


class DaftarTransaksi(BaseModel):
    transaksi: list[Transaksi]


def build_system_prompt(today_iso: str) -> str:
    return f"""Kamu adalah mesin ekstraksi data pengeluaran yang ketat dan presisi.
Tugasmu hanya membaca foto struk/kwitansi/bukti transfer atau teks chat, lalu mengembalikan JSON valid sesuai skema.
Tanggal hari ini adalah {today_iso}.

ATURAN BACA ANGKA & TANGGAL:
1. Nominal wajib berupa angka bulat (integer, tanpa "Rp", titik, atau koma). Contoh: 56k -> 56000.
2. Ambil HANYA Total Akhir yang dibayar (termasuk PPN/PB1/service charge/biaya admin).
   DILARANG mengambil Subtotal, Harga Satuan, Uang Tunai yang diberikan, atau Kembalian.
3. Ubah semua tanggal ke format ISO YYYY-MM-DD dengan asumsi format lokal Indonesia (DD/MM/YYYY).
   Jika input berupa teks chat tanpa tanggal eksplisit, gunakan tanggal hari ini ({today_iso}).
4. Pada kwitansi tulisan tangan, cocokkan angka Rp dengan teks "Terbilang".
5. Jika dalam 1 chat ada beberapa pengeluaran, pecah menjadi beberapa item dalam array "transaksi".

ATURAN KLASIFIKASI:
- Jika terkait KUD Nomontang / site / tambang / solar alat -> jenis "Kerja / Reimburse", proyek "KUD Nomontang", status_reimburse "Belum Diajukan".
- Jika terkait Southern Archipelago / SGX / board -> proyek "Southern Archipelago".
- Jika terkait LSP EKI / asesor / mengajar -> proyek "LSP EKI".
- Jika terkait konsultansi -> proyek "Konsultansi".
- Selain itu -> jenis "Pribadi", proyek "Pribadi", status_reimburse "Tidak Perlu".

ATURAN ANTI-MENGARANG (WAJIB):
- Jika tanggal, nama merchant/keterangan, metode bayar, atau nominal tidak ada, buram, terpotong, dicoret, atau angka Rp tidak cocok dengan teks Terbilang:
  -> Isi field tersebut dengan null (JANGAN menebak).
  -> Wajib set "needs_review": true dan tulis alasannya di "alasan_review"."""


# ==============================================================================
# 3. KONEKSI GOOGLE SHEETS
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

    today_iso = date.today().isoformat()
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

        ws.update_acell(f"A{next_row}", trx.tanggal or date.today().isoformat())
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
# 4. EKSTRAKSI MULTIMODAL VIA GEMINI API + GUARDRAIL
# ==============================================================================
def ekstrak_pengeluaran(
    teks: Optional[str] = None,
    image_bytes: Optional[bytes] = None,
    mime_type: str = "image/jpeg",
) -> list[Transaksi]:
    if not genai_client:
        raise RuntimeError("GEMINI_API_KEY belum diatur.")

    today_iso = date.today().isoformat()
    contents = []
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type))
        contents.append(teks or "Ekstrak data pengeluaran dari foto struk/kwitansi ini.")
    else:
        contents.append(teks or "")

    response = genai_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=build_system_prompt(today_iso),
            response_mime_type="application/json",
            response_schema=DaftarTransaksi,
            temperature=0.0,
        ),
    )

    parsed = DaftarTransaksi.model_validate_json(response.text)
    sumber_aktual: SumberEnum = "Foto Struk" if image_bytes else "Chat"
    for item in parsed.transaksi:
        item.sumber = sumber_aktual
    return parsed.transaksi


def evaluasi_guardrail(daftar: list[Transaksi]) -> tuple[bool, list[str]]:
    alasan = []
    for idx, trx in enumerate(daftar, start=1):
        if trx.needs_review and trx.alasan_review:
            alasan.append(f"Item {idx}: {trx.alasan_review}")
        if not trx.nominal or trx.nominal <= 0:
            alasan.append(f"Item {idx}: nominal kosong/tidak valid.")
        if not trx.metode_bayar:
            alasan.append(f"Item {idx}: metode bayar belum disebutkan.")
        if trx.nominal and trx.nominal >= REVIEW_AMOUNT_THRESHOLD:
            alasan.append(
                f"Item {idx}: nominal besar ({format_rp(trx.nominal)}), perlu konfirmasi."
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
        "Halo! Risa (Cloud Run 24/7) siap bantu rekap pengeluaranmu.\n\n"
        "- Kirim foto struk/transfer atau ketik pengeluaran\n"
        "- Ketik 'rekap hari ini' atau /rekap\n"
        "- Ketik 'rekap bulan ini' atau /rekapbulan"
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


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        await update.message.reply_text("Maaf, bot ini bersifat pribadi.")
        return

    msg = update.message
    teks = (msg.text or msg.caption or "").strip()
    low = teks.lower()

    if not msg.photo and low in {"halo", "hai", "hi", "hello", "p", "tes", "test", "risa"}:
        await msg.reply_text(
            "Halo! Aku Risa. Langsung kirim foto struk/chat pengeluaran, "
            "atau ketik 'rekap hari ini' / 'rekap bulan ini' ya."
        )
        return

    if not msg.photo and any(k in low for k in ("rekap", "total pengeluaran", "ringkasan")):
        mode = "bulan" if "bulan" in low else "hari"
        try:
            await msg.reply_text(ambil_rekap_sheets(mode=mode))
        except Exception as e:
            logger.exception("Gagal membaca rekap")
            await msg.reply_text(f"Gagal membaca Google Sheets: {repr(e)}")
        return

    pending: Optional[list[Transaksi]] = context.user_data.get("pending")
    if pending and not msg.photo and teks:
        if low in {"batal", "cancel", "tidak"}:
            context.user_data.pop("pending", None)
            await msg.reply_text("Oke, transaksi tertunda dibatalkan.")
            return

        metode_map = {
            "qris": "QRIS",
            "cash": "Cash",
            "tunai": "Cash",
            "transfer": "Transfer Bank",
            "debit": "Kartu Kredit / Debit",
            "kredit": "Kartu Kredit / Debit",
            "ewallet": "E-Wallet",
            "e-wallet": "E-Wallet",
            "gopay": "E-Wallet",
            "ovo": "E-Wallet",
            "dana": "E-Wallet",
        }
        matched_metode = next(
            (val for key, val in metode_map.items() if key in low), None
        )

        if matched_metode or low in {"ya", "ok", "oke", "simpan", "lanjut"}:
            for t in pending:
                if matched_metode and not t.metode_bayar:
                    t.metode_bayar = matched_metode
                if not t.tanggal:
                    t.tanggal = date.today().isoformat()
            saved, skipped = simpan_ke_sheets(pending)
            context.user_data.pop("pending", None)
            reply = f"Tersimpan {saved} transaksi ke Google Sheets:\n{format_ringkasan(pending)}"
            if skipped:
                reply += f"\n\nDilewati (duplikat): {', '.join(skipped)}"
            await msg.reply_text(reply)
            return

    image_bytes = None
    if msg.photo:
        photo_file = await msg.photo[-1].get_file()
        buf = io.BytesIO()
        await photo_file.download_to_memory(buf)
        image_bytes = buf.getvalue()

    await msg.reply_text("Sebentar, Risa baca datanya dulu...")
    try:
        daftar = ekstrak_pengeluaran(teks=teks, image_bytes=image_bytes)
    except Exception as e:
        logger.exception("Gagal mengekstrak pengeluaran")
        await msg.reply_text(f"Gagal memproses data: {e}")
        return

    if not daftar:
        await msg.reply_text(
            "Tidak ada transaksi pengeluaran yang terdeteksi. "
            "Kirim detail pengeluaran (misal: 'kopi 25k qris') atau ketik 'rekap bulan ini'."
        )
        return

    perlu_konfirmasi, alasan = evaluasi_guardrail(daftar)
    if perlu_konfirmasi:
        context.user_data["pending"] = daftar
        alasan_txt = "\n".join(f"- {a}" for a in alasan)
        await msg.reply_text(
            f"Risa butuh konfirmasi dulu sebelum simpan:\n\n"
            f"{format_ringkasan(daftar)}\n\n"
            f"Catatan guardrail:\n{alasan_txt}\n\n"
            f"Balas metode bayarnya (misal: QRIS / Cash / Transfer), ketik 'simpan' untuk lanjut, atau 'batal'."
        )
        return

    saved, skipped = simpan_ke_sheets(daftar)
    reply = f"Berhasil dicatat ({saved} transaksi):\n{format_ringkasan(daftar)}"
    if skipped:
        reply += f"\n\nDilewati (terdeteksi duplikat): {', '.join(skipped)}"
    await msg.reply_text(reply)


# ==============================================================================
# 6. FASTAPI WEBHOOK SERVER UNTUK GOOGLE CLOUD RUN
# ==============================================================================
ptb_app = (
    Application.builder().token(TELEGRAM_BOT_TOKEN).updater(None).build()
    if TELEGRAM_BOT_TOKEN
    else None
)
if ptb_app:
    ptb_app.add_handler(CommandHandler("start", cmd_start))
    ptb_app.add_handler(CommandHandler("rekap", cmd_rekap_hari))
    ptb_app.add_handler(CommandHandler("rekapbulan", cmd_rekap_bulan))
    ptb_app.add_handler(
        MessageHandler((filters.TEXT | filters.PHOTO) & ~filters.COMMAND, handle_message)
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    if ptb_app:
        await ptb_app.initialize()
        await ptb_app.start()
    yield
    if ptb_app:
        await ptb_app.stop()
        await ptb_app.shutdown()


web_app = FastAPI(lifespan=lifespan)


@web_app.get("/")
async def healthcheck():
    return {"status": "ok", "bot": "RisaGeminiBot"}


@web_app.post("/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Optional[str] = Header(default=None),
):
    if WEBHOOK_SECRET and x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not ptb_app:
        raise HTTPException(status_code=500, detail="TELEGRAM_BOT_TOKEN belum diatur")

    data = await request.json()
    update = Update.de_json(data, ptb_app.bot)
    await ptb_app.process_update(update)
    return {"ok": True}


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(web_app, host="0.0.0.0", port=port)