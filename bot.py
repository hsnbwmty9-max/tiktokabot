import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

# إعدادات تحسين جودة فيديوهات تيك توك
# - الإرسال كملف (document) لمنع تيليغرام من إعادة ضغط الفيديو
# - فلتر lanczos + شحذ خفيف عند التصغير لتفاصيل أوضح
# - الإطارات حسب المصدر (بدون تكرار الفريمات) مع سقف TARGET_FPS
# - preset أبطأ لجودة أعلى بنفس الحجم تقريباً
# - مسار HDR لا يعلّم الفيديو BT.709 إلا إذا تم تحويل الألوان فعلياً
# - حد التنزيل الصحيح: 20MB عبر Bot API العادي، أو حتى 2GB عبر Local Bot API Server
TARGET_WIDTH = int(os.getenv("TARGET_WIDTH", "1080"))
TARGET_HEIGHT = int(os.getenv("TARGET_HEIGHT", "1920"))
MAX_FPS = int(os.getenv("TARGET_FPS", "60"))
FFMPEG_PRESET = os.getenv("FFMPEG_PRESET", "medium")
FFMPEG_CRF = os.getenv("FFMPEG_CRF", "20")
VIDEO_MAXRATE = os.getenv("VIDEO_MAXRATE", "12M")
VIDEO_BUFSIZE = os.getenv("VIDEO_BUFSIZE", "24M")
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192k")
FFMPEG_THREADS = os.getenv("FFMPEG_THREADS", "2")
FFMPEG_TIMEOUT = int(os.getenv("FFMPEG_TIMEOUT", "900"))
LOCAL_BOT_API_URL = os.getenv("LOCAL_BOT_API_URL", "").strip().rstrip("/")

if LOCAL_BOT_API_URL:
    MAX_INPUT_BYTES = 2000 * 1024 * 1024
    MAX_OUTPUT_BYTES = 2000 * 1024 * 1024
else:
    MAX_INPUT_BYTES = 20 * 1024 * 1024
    MAX_OUTPUT_BYTES = 50 * 1024 * 1024


def sanitize_token(raw: str) -> str:
    return "".join(ch for ch in (raw or "") if ch.isprintable() and ch not in "\r\n\t ").strip()


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def has_ffprobe() -> bool:
    return shutil.which("ffprobe") is not None


def _parse_rate(rate: str | None) -> float | None:
    if not rate or "/" not in rate:
        return None
    num, den = rate.split("/", 1)
    try:
        n, d = float(num), float(den)
    except ValueError:
        return None
    if d == 0 or n <= 0:
        return None
    return n / d


def probe_video_info(input_path: str) -> dict:
    info = {"is_hdr": False, "duration": None, "width": None, "height": None, "fps": None}
    if not has_ffprobe():
        return info
    try:
        cmd = [
            "ffprobe",
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_streams",
            "-select_streams",
            "v:0",
            input_path,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
        if proc.returncode != 0 or not proc.stdout.strip():
            return info
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if not streams:
            return info
        v = streams[0]
        color_transfer = (v.get("color_transfer") or "").lower()
        color_primaries = (v.get("color_primaries") or "").lower()
        pix_fmt = (v.get("pix_fmt") or "").lower()
        if color_transfer in ("smpte2084", "arib-std-b67") or color_primaries == "bt2020" or "10" in pix_fmt:
            info["is_hdr"] = True
        if v.get("width"):
            info["width"] = int(v["width"])
        if v.get("height"):
            info["height"] = int(v["height"])
        if v.get("duration"):
            info["duration"] = int(float(v["duration"]))
        info["fps"] = _parse_rate(v.get("avg_frame_rate")) or _parse_rate(v.get("r_frame_rate"))
    except Exception:
        pass
    return info


def pick_output_fps(src_fps: float | None) -> int:
    # لا نكرر الفريمات: نأخذ fps المصدر مقرّباً، بين 24 والسقف
    if not src_fps:
        return MAX_FPS
    return max(24, min(round(src_fps), MAX_FPS))


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    print(f"Health server running on port {port}...")
    server.serve_forever()


def keep_alive_loop() -> None:
    url = sanitize_token(os.getenv("RENDER_EXTERNAL_URL", ""))
    if not url:
        print("RENDER_EXTERNAL_URL غير مضبوط، تم تخطي التنشيط الذاتي.")
        return

    interval = 10 * 60
    while True:
        time.sleep(interval)
        try:
            requests.get(url, timeout=15)
            print("Keep-alive ping sent.")
        except Exception as e:
            print(f"Keep-alive ping failed: {e}")


def _build_ffmpeg_cmd(
    input_path: str,
    output_path: str,
    width: int,
    height: int,
    fps: int,
    preset: str,
    crf: str,
    maxrate: str,
    bufsize: str,
    is_hdr: bool,
    use_zscale: bool,
    downscale: bool,
) -> list[str]:
    # شحذ خفيف بعد التصغير فقط، لتعويض النعومة الناتجة عن تقليل الدقة
    sharpen = ",unsharp=5:5:0.5:5:5:0.0" if downscale else ""
    scale_part = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black"
        f"{sharpen},fps={fps}"
    )

    if is_hdr and use_zscale:
        vf_filter = (
            f"{scale_part},"
            "zscale=t=linear:npl=100,format=gbrpf32le,"
            "zscale=p=bt709,tonemap=tonemap=hable:desat=0,"
            "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    else:
        vf_filter = f"{scale_part},format=yuv420p"

    level = "4.2" if fps >= 60 else "4.1"

    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        FFMPEG_THREADS,
        "-fflags",
        "+genpts",
        "-i",
        input_path,
        "-vf",
        vf_filter,
        "-fps_mode",
        "cfr",
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        crf,
        "-maxrate",
        maxrate,
        "-bufsize",
        bufsize,
        "-profile:v",
        "high",
        "-level",
        level,
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-colorspace",
        "bt709",
        "-color_range",
        "tv",
        "-g",
        str(fps * 2),
        "-bf",
        "2",
        "-c:a",
        "aac",
        "-profile:a",
        "aac_low",
        "-b:a",
        AUDIO_BITRATE,
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        output_path,
    ]
    return cmd


def transcode_for_tiktok(input_path: str, output_path: str) -> tuple[bool, str, dict, str]:
    info = probe_video_info(input_path)
    is_hdr = info["is_hdr"]
    fps = pick_output_fps(info["fps"])
    info["out_fps"] = fps
    downscale = bool(
        info["width"]
        and info["height"]
        and (info["width"] > TARGET_WIDTH or info["height"] > TARGET_HEIGHT)
    )

    # مهم: في HDR لا نعود أبداً لمسار بدون tonemap، لأنه يعطي ألواناً مزاحة
    if is_hdr:
        attempts = [
            (FFMPEG_PRESET, FFMPEG_CRF, True, "HDR إلى SDR"),
            ("faster", "22", True, "HDR إلى SDR، بديل أسرع"),
        ]
    else:
        attempts = [
            (FFMPEG_PRESET, FFMPEG_CRF, False, "قياسي"),
            ("faster", "22", False, "بديل أسرع"),
        ]

    last_err = ""
    for preset, crf, use_zscale, note in attempts:
        cmd = _build_ffmpeg_cmd(
            input_path,
            output_path,
            TARGET_WIDTH,
            TARGET_HEIGHT,
            fps,
            preset,
            crf,
            VIDEO_MAXRATE,
            VIDEO_BUFSIZE,
            is_hdr,
            use_zscale,
            downscale,
        )
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=FFMPEG_TIMEOUT,
            )
            if proc.returncode == 0 and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                if os.path.getsize(output_path) <= MAX_OUTPUT_BYTES:
                    return True, note, info, ""
                last_err = "الناتج أكبر من الحد المسموح للإرسال."
            else:
                last_err = (proc.stderr or "")[-500:]
        except subprocess.TimeoutExpired:
            last_err = "انتهت مهلة المعالجة. جرّب مقطعاً أقصر."
        except Exception as e:
            last_err = str(e)

    return False, "", info, last_err


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل لي فيديو (أو ملف MP4) وسأجهّزه بإعدادات متوافقة مع تيك توك (1080x1920، فريمات حسب المصدر حتى 60fps، معالجة ألوان HDR إلى SDR BT.709، وfaststart). "
        "سأرسله لك كملف بدون إعادة ضغط من تيليغرام."
    )


async def handle_video_or_doc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if not message:
        return

    media = message.video or message.document
    if not media:
        return

    if message.document:
        mime = (message.document.mime_type or "").lower()
        fname = (message.document.file_name or "").lower()
        if not (mime.startswith("video/") or fname.endswith((".mp4", ".mov", ".mkv", ".webm"))):
            return

    if not has_ffmpeg():
        await message.reply_text(
            "أداة ffmpeg غير مثبتة في بيئة التشغيل الحالية. استخدم Dockerfile يثبت ffmpeg ثم أعد النشر."
        )
        return

    file_size = getattr(media, "file_size", None) or 0
    if file_size > MAX_INPUT_BYTES:
        limit_mb = MAX_INPUT_BYTES // (1024 * 1024)
        await message.reply_text(
            f"حجم الفيديو أكبر من الحد المسموح للبوت ({limit_mb}MB). أرسل مقطعاً أقصر أو بضغط أقل."
        )
        return

    status_msg = await message.reply_text("جاري تنزيل الفيديو وفحص الألوان...")

    in_tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
    in_tmp.close()
    out_tmp = tempfile.NamedTemporaryFile(delete=False, suffix="_tiktok_fixed.mp4")
    out_tmp.close()

    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=in_tmp.name)

        await status_msg.edit_text(f"جاري المعالجة ({TARGET_WIDTH}x{TARGET_HEIGHT} • BT.709)...")
        ok, note, info, err = await asyncio.to_thread(
            transcode_for_tiktok, in_tmp.name, out_tmp.name
        )
        if not ok or not os.path.exists(out_tmp.name) or os.path.getsize(out_tmp.name) == 0:
            await status_msg.edit_text(f"تعذر تجهيز الفيديو: {err[:280] or 'خطأ غير معروف'}")
            return

        await status_msg.edit_text("جاري إرسال الملف...")
        fps = info.get("out_fps", MAX_FPS)
        with open(out_tmp.name, "rb") as out_file:
            await message.reply_document(
                document=out_file,
                filename=f"tiktok_{TARGET_WIDTH}x{TARGET_HEIGHT}_{fps}fps.mp4",
                caption=(
                    f"تم التجهيز: {TARGET_WIDTH}x{TARGET_HEIGHT} • {fps}fps CFR • BT.709 ({note})\n"
                    "هذا الملف مرسل بدون إعادة ضغط من تيليغرام، ارفعه على تيك توك مباشرة."
                ),
            )
        await status_msg.delete()
    except Exception as e:
        await status_msg.edit_text(f"حدث خطأ أثناء المعالجة أو الإرسال: {str(e)[:240]}")
    finally:
        for p in (in_tmp.name, out_tmp.name):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "أرسل ملف الفيديو مباشرة (وليس رابط تيك توك) لتجهيزه بأفضل توافق مع تيك توك."
    )


def main() -> None:
    bot_token = sanitize_token(os.getenv("BOT_TOKEN", ""))
    if not bot_token:
        raise RuntimeError("يرجى تعيين BOT_TOKEN في المتغيرات البيئية.")

    threading.Thread(target=start_health_server, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()

    builder = (
        Application.builder()
        .token(bot_token)
        .read_timeout(180)
        .write_timeout(180)
        .connect_timeout(60)
    )
    if LOCAL_BOT_API_URL:
        builder = (
            builder.base_url(f"{LOCAL_BOT_API_URL}/bot")
            .base_file_url(f"{LOCAL_BOT_API_URL}/file/bot")
            .local_mode(True)
        )
    app = builder.build()

    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, handle_video_or_doc))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("Bot (TikTok Fixed HQ encoder v2) is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
