import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

SCRIPT_NAME = "SRTFORGE"
VERSION = "2.0"
WATERMARK = "by iam404ali"

AUDIO_EXTS = {
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg",
    ".opus", ".webm", ".wma", ".aiff", ".mp4", ".mkv",
}
SPINNER = ("|", "/", "-", "\\")


def term_cols() -> int:
    try:
        return max(44, shutil.get_terminal_size((80, 24)).columns)
    except Exception:
        return 80


def fmt_srt(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    hh, rem = divmod(ms, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1000)
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def fmt_clock(sec: float) -> str:
    s = max(0, int(sec))
    hh, rem = divmod(s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def file_fingerprint(path: Path) -> str:
    st = path.stat()
    raw = f"{path.resolve()}|{st.st_size}|{int(st.st_mtime)}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]


def probe_duration(path: Path) -> float:
    if shutil.which("ffprobe"):
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ]
        out = subprocess.run(cmd, capture_output=True, text=True)
        if out.returncode == 0:
            try:
                return max(0.0, float(out.stdout.strip()))
            except ValueError:
                pass
    if path.suffix.lower() == ".wav":
        with wave.open(str(path), "rb") as wf:
            return wf.getnframes() / max(1, wf.getframerate())
    return 0.0


def find_audio_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    if target.is_dir():
        return sorted(p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS)
    return []


def resolve_output_path(input_path: Path, out_arg: str | None) -> Path:
    if out_arg:
        out = Path(out_arg).expanduser()
        if (out.exists() and out.is_dir()) or str(out_arg).endswith(("/", "\\")):
            out.mkdir(parents=True, exist_ok=True)
            return out / f"{input_path.stem}.srt"
        out.parent.mkdir(parents=True, exist_ok=True)
        return out if out.suffix.lower() == ".srt" else out.with_suffix(".srt")
    out_dir = Path.cwd() / "SRTFORGE_output"
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / f"{input_path.stem}.srt"


def print_banner():
    cols = min(64, term_cols())
    inner = cols - 2
    print(f"+{'=' * inner}+")
    print(f"|{f'{SCRIPT_NAME} v{VERSION}'.center(inner)}|")
    print(f"|{WATERMARK.center(inner)}|")
    print(f"+{'=' * inner}+")


class LiveAnimator:
    def __init__(self, label: str, duration: float):
        self.label = label
        self.duration = max(0.0, duration)
        self.pos = 0.0
        self.stage = "INIT"
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()
        self.tick = 0
        self.start = time.time()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start_ui(self):
        self.thread.start()

    def update(self, pos: float | None = None, stage: str | None = None):
        with self.lock:
            if pos is not None:
                self.pos = max(0.0, pos)
            if stage is not None:
                self.stage = stage

    def _loop(self):
        while not self.stop_evt.is_set():
            self._draw()
            time.sleep(0.14)
        self._draw(final=True)
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _draw(self, final: bool = False):
        cols = term_cols() - 1
        with self.lock:
            pos = self.pos
            stage = self.stage
        spin = SPINNER[self.tick % len(SPINNER)]
        self.tick += 1
        elapsed = fmt_clock(time.time() - self.start)

        if self.duration > 0.5:
            pct = min(100.0, (pos / self.duration) * 100.0)
            bar_w = max(8, min(22, cols - 50))
            fill = int(round((pct / 100.0) * bar_w))
            bar = "#" * fill + "-" * (bar_w - fill)
            line = (
                f"\r{spin} [{self.label}] [{bar}] {pct:5.1f}% "
                f"{fmt_clock(pos)}/{fmt_clock(self.duration)} {stage} ({elapsed})"
            )
        else:
            line = f"\r{spin} [{self.label}] {fmt_clock(pos)} {stage} ({elapsed})"

        if len(line) > cols:
            line = line[: max(10, cols - 3)] + "..."
        sys.stdout.write("\r\033[2K" + line)
        sys.stdout.flush()

    def stop(self):
        self.stop_evt.set()
        self.thread.join(timeout=1.0)


def extract_wav_chunk(src: Path, dst_wav: Path, start_sec: float, dur_sec: float):
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{start_sec:.3f}",
        "-t", f"{dur_sec:.3f}",
        "-i", str(src),
        "-ac", "1", "-ar", "16000", "-f", "wav", str(dst_wav),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "ffmpeg chunk extraction failed")


def detect_segments_wav(
    wav_path: Path,
    offset_sec: float,
    mode: str,
    min_gap: float = 0.28,
) -> list[tuple[float, float, str]]:
    frame_ms = 50
    segments = []
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        step = max(1, int(sr * frame_ms / 1000))
        energies = []
        while True:
            raw = wf.readframes(step)
            if not raw:
                break
            samples = memoryview(raw).cast("h")
            if not samples:
                break
            total = 0
            n = len(samples)
            stride = max(1, n // 64)
            cnt = 0
            for i in range(0, n, stride):
                v = samples[i]
                total += -v if v < 0 else v
                cnt += 1
            energies.append(total / max(1, cnt))

    if not energies:
        return []

    avg_e = sum(energies) / len(energies)
    thresh = avg_e * (0.35 if mode == "1" else 0.65)
    min_dur = 0.45 if mode == "1" else 1.5
    max_dur = 4.0 if mode == "1" else 8.0

    active = False
    seg_start = 0.0
    last_active = 0.0
    for idx, e in enumerate(energies):
        t = offset_sec + (idx * frame_ms / 1000.0)
        if e >= thresh:
            if not active:
                active = True
                seg_start = t
            last_active = t
        elif active and (t - last_active) >= min_gap:
            end_t = max(seg_start + min_dur, last_active + 0.15)
            label = "[Voice Segment]" if mode == "1" else "[Beat / Section]"
            segments.append((seg_start, end_t, label))
            active = False

    if active:
        end_t = max(seg_start + min_dur, offset_sec + len(energies) * frame_ms / 1000.0)
        label = "[Voice Segment]" if mode == "1" else "[Beat / Section]"
        segments.append((seg_start, end_t, label))

    final_segs = []
    for s, e, lbl in segments:
        cur = s
        while e - cur > max_dur:
            final_segs.append((cur, cur + max_dur, lbl))
            cur += max_dur
        if e - cur >= 0.25:
            final_segs.append((cur, e, lbl))
    return final_segs


def group_words_pause_aware(
    words: list[tuple[float, float, str]],
    pause_split: float = 0.28,
    max_words: int = 4,
    max_chars: int = 42,
) -> list[tuple[float, float, str]]:
    grouped = []
    buf = []
    cur_chars = 0

    def flush():
        nonlocal cur_chars
        if not buf:
            return
        s = buf[0][0]
        e = max(s + 0.12, buf[-1][1])
        txt = " ".join(w[2] for w in buf).strip()
        if txt:
            grouped.append((s, e, txt))
        buf.clear()
        cur_chars = 0

    for s, e, txt in words:
        t = txt.strip()
        if not t:
            continue
        if buf:
            gap = s - buf[-1][1]
            next_chars = cur_chars + len(t) + 1
            if gap >= pause_split or len(buf) >= max_words or next_chars > max_chars:
                flush()
        buf.append((s, e, t))
        cur_chars += len(t) + (1 if cur_chars else 0)

    flush()
    return grouped


def load_lyrics_lines(lyrics_path: Path | None) -> list[str]:
    if not lyrics_path or not lyrics_path.exists():
        return []
    lines = []
    for raw in lyrics_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        txt = raw.strip()
        if not txt:
            continue
        if txt.startswith("[") and "]" in txt:
            txt = txt.split("]", 1)[1].strip()
        if txt:
            lines.append(txt)
    return lines


def try_whisper_words(
    chunk_wav: Path,
    model_size: str,
    language: str | None,
) -> list[tuple[float, float, str]] | None:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        return None
    cache = getattr(try_whisper_words, "_models", {})
    key = (model_size, language or "auto")
    if key not in cache:
        cache[key] = WhisperModel(model_size, device="cpu", compute_type="int8")
        try_whisper_words._models = cache
    model = cache[key]
    segs, _ = model.transcribe(str(chunk_wav), word_timestamps=True, language=language)
    out = []
    for seg in segs:
        if seg.words:
            for w in seg.words:
                txt = w.word.strip()
                if txt:
                    out.append((float(w.start), max(float(w.start) + 0.08, float(w.end)), txt))
        else:
            txt = seg.text.strip()
            if txt:
                out.append((float(seg.start), max(float(seg.start) + 0.25, float(seg.end)), txt))
    return out


def load_manifest(manifest_path: Path) -> dict:
    if manifest_path.exists():
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"completed_chunks": [], "entries": []}


def save_manifest(manifest_path: Path, payload: dict):
    tmp = manifest_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(manifest_path)


def write_srt(entries: list[tuple[float, float, str]], out_path: Path, watermark_cue: bool = False):
    blocks = []
    prev_end = 0.0
    idx = 1
    for s, e, txt in entries:
        s = max(s, prev_end + 0.01 if idx > 1 else s)
        e = max(s + 0.12, e)
        blocks.append(f"{idx}\n{fmt_srt(s)} --> {fmt_srt(e)}\n{txt.strip()}\n")
        prev_end = e
        idx += 1

    if watermark_cue:
        ws = prev_end + 0.25
        we = ws + 2.0
        blocks.append(f"{idx}\n{fmt_srt(ws)} --> {fmt_srt(we)}\n{WATERMARK}\n")

    out_path.write_text("\n".join(blocks).strip() + ("\n" if blocks else ""), encoding="utf-8")


def process_audio_file(
    src: Path,
    out_path: Path,
    mode: str,
    chunk_minutes: float = 10.0,
    model_size: str = "small",
    language: str | None = None,
    lyrics_lines: list[str] | None = None,
    music_policy: str = "mix",
    pause_split: float = 0.28,
    max_words: int = 4,
    max_chars: int = 42,
    watermark_cue: bool = False,
    resume: bool = False,
):
    if not has_ffmpeg():
        raise RuntimeError("ffmpeg and ffprobe are required for auto-format & 24h chunking.")

    duration = probe_duration(src)
    mode_label = "VOICE" if mode == "1" else "MUSIC"
    ui = LiveAnimator(f"{SCRIPT_NAME}:{mode_label}", duration)
    ui.start_ui()

    chunk_sec = max(30.0, chunk_minutes * 60.0)
    total_len = duration if duration > 0 else chunk_sec
    manifest_path = out_path.parent / f".{out_path.stem}_{file_fingerprint(src)}_manifest.json"
    manifest = load_manifest(manifest_path) if resume else {"completed_chunks": [], "entries": []}
    done_chunks = set(manifest.get("completed_chunks", []))
    all_entries: list[tuple[float, float, str]] = [
        (float(x[0]), float(x[1]), str(x[2])) for x in manifest.get("entries", [])
    ]
    lyrics_idx = sum(
        1 for _, _, txt in all_entries
        if mode == "2" and not txt.startswith("[")
    )

    try:
        with tempfile.TemporaryDirectory(prefix="srtforge_") as tmp:
            tmp_dir = Path(tmp)
            pos = 0.0
            part = 0
            while True:
                if duration > 0 and pos >= duration:
                    break
                part += 1
                dur_here = chunk_sec if duration <= 0 else min(chunk_sec, duration - pos)
                if part in done_chunks:
                    pos += dur_here
                    ui.update(pos=min(pos, total_len), stage=f"SKIP#{part}")
                    if duration <= 0:
                        break
                    continue

                wav_path = tmp_dir / f"part_{part}.wav"
                ui.update(pos=pos, stage=f"EXTRACT#{part}")
                extract_wav_chunk(src, wav_path, pos, dur_here)

                chunk_entries: list[tuple[float, float, str]] = []
                if mode == "1":
                    ui.update(pos=pos, stage=f"ALIGN#{part}")
                    words = try_whisper_words(wav_path, model_size, language)
                    if words:
                        shifted = [(pos + s, pos + e, txt) for s, e, txt in words]
                        chunk_entries = group_words_pause_aware(
                            shifted, pause_split=pause_split, max_words=max_words, max_chars=max_chars
                        )
                    else:
                        chunk_entries = detect_segments_wav(wav_path, pos, mode="1", min_gap=pause_split)
                else:
                    ui.update(pos=pos, stage=f"BEAT#{part}")
                    segs = detect_segments_wav(wav_path, pos, mode="2", min_gap=0.45)
                    for s, e, lbl in segs:
                        if lyrics_lines and lyrics_idx < len(lyrics_lines):
                            chunk_entries.append((s, e, lyrics_lines[lyrics_idx]))
                            lyrics_idx += 1
                        elif music_policy == "mix":
                            chunk_entries.append((s, e, lbl))
                        elif music_policy == "instrumental-only":
                            chunk_entries.append((s, e, "[Instrumental]"))

                all_entries.extend(chunk_entries)
                done_chunks.add(part)
                manifest = {
                    "watermark": WATERMARK,
                    "completed_chunks": sorted(done_chunks),
                    "entries": [[s, e, t] for s, e, t in all_entries],
                }
                save_manifest(manifest_path, manifest)

                pos += dur_here
                ui.update(pos=min(pos, total_len), stage=f"DONE#{part}")
                wav_path.unlink(missing_ok=True)
                if duration <= 0:
                    break

        ui.update(pos=total_len, stage="WRITE_SRT")
        write_srt(all_entries, out_path, watermark_cue=watermark_cue)
        if manifest_path.exists():
            manifest_path.unlink(missing_ok=True)
    finally:
        ui.stop()

    meta = {
        "script": SCRIPT_NAME,
        "version": VERSION,
        "watermark": WATERMARK,
        "input": str(src),
        "output": str(out_path),
        "mode": mode_label,
        "music_policy": music_policy if mode == "2" else None,
        "duration_sec": round(duration, 2),
        "cues": len(all_entries) + (1 if watermark_cue else 0),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    out_path.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


def interactive_menu():
    print_banner()
    print("[1] Voice Mode (pause-aware word/phrase sync)")
    print("[2] Music Mode (beat/section + optional lyrics)")
    mode = input("Select mode [1]: ").strip() or "1"
    if mode not in ("1", "2"):
        mode = "1"

    raw_in = input("Audio file or folder path: ").strip().strip('"').strip("'")
    files = find_audio_files(Path(raw_in).expanduser())
    if not files:
        print("[!] No supported audio files found.")
        return

    lyrics_lines = []
    music_policy = "mix"
    if mode == "2":
        raw_lyr = input("Lyrics/LRC file (optional, Enter=skip): ").strip().strip('"').strip("'")
        if raw_lyr:
            lyrics_lines = load_lyrics_lines(Path(raw_lyr).expanduser())
        print("[1] mix  [2] instrumental-only  [3] strict")
        pol = input("Music policy [1]: ").strip() or "1"
        music_policy = {"1": "mix", "2": "instrumental-only", "3": "strict"}.get(pol, "mix")

    chunk_raw = input("Chunk minutes [10]: ").strip() or "10"
    chunk_min = float(chunk_raw) if chunk_raw.replace(".", "", 1).isdigit() else 10.0
    out_dir_raw = input("Output folder (Enter=SRTFORGE_output): ").strip()
    resume = input("Resume previous run? (y/N): ").strip().lower() == "y"
    wm_cue = input(f"Add '{WATERMARK}' end cue? (y/N): ").strip().lower() == "y"

    for f in files:
        out_path = resolve_output_path(f, out_dir_raw or None)
        meta = process_audio_file(
            f,
            out_path,
            mode=mode,
            chunk_minutes=chunk_min,
            lyrics_lines=lyrics_lines,
            music_policy=music_policy,
            watermark_cue=wm_cue,
            resume=resume,
        )
        print(f"[+] {f.name} -> {out_path} ({meta['cues']} cues) [{WATERMARK}]")


def main():
    p = argparse.ArgumentParser(description=f"{SCRIPT_NAME} v{VERSION} {WATERMARK}")
    p.add_argument("input_path", nargs="?", help="Audio file or folder")
    p.add_argument("--mode", choices=["1", "2"], default="1", help="1=Voice, 2=Music")
    p.add_argument("-o", "--output", help="Output .srt file or folder")
    p.add_argument("--lyrics", help="Optional .txt or .lrc for Music mode")
    p.add_argument("--music-policy", choices=["mix", "instrumental-only", "strict"], default="mix")
    p.add_argument("--chunk-minutes", type=float, default=10.0)
    p.add_argument("--pause-split", type=float, default=0.28)
    p.add_argument("--max-words", type=int, default=4)
    p.add_argument("--max-chars", type=int, default=42)
    p.add_argument("--model", default="small")
    p.add_argument("--lang", default=None)
    p.add_argument("--watermark-cue", action="store_true", help=f"Append '{WATERMARK}' cue at end")
    p.add_argument("--resume", action="store_true", help="Resume from saved chunk manifest")
    args = p.parse_args()

    if not args.input_path:
        interactive_menu()
        return

    files = find_audio_files(Path(args.input_path).expanduser())
    if not files:
        print("[!] No supported audio files found.", file=sys.stderr)
        sys.exit(1)

    lyrics_lines = load_lyrics_lines(Path(args.lyrics).expanduser()) if args.lyrics else []
    for f in files:
        out_path = resolve_output_path(f, args.output)
        meta = process_audio_file(
            src=f,
            out_path=out_path,
            mode=args.mode,
            chunk_minutes=args.chunk_minutes,
            model_size=args.model,
            language=args.lang,
            lyrics_lines=lyrics_lines,
            music_policy=args.music_policy,
            pause_split=args.pause_split,
            max_words=args.max_words,
            max_chars=args.max_chars,
            watermark_cue=args.watermark_cue,
            resume=args.resume,
        )
        print(f"[+] {f.name} -> {out_path} ({meta['cues']} cues) [{WATERMARK}]")


if __name__ == "__main__":
    main()
