"""
Phoenix Kratos Voice Server
===========================
Free pipeline:  text -> edge-tts (neural TTS) -> RVC Kratos model -> speaker

  GET /health                    -> "ok"
  GET /speak?text=...            -> audio/wav in the REAL Kratos voice

Run:  python voice/kratos_server.py
Port: 8125  (the page auto-falls-back to deep system TTS if this is down)

Voice model: "Kratos150e" -- RVC v2 trained on Christopher Judge's Kratos
(God of War), community model from huggingface.co/Goldeath (non-commercial).
"""
import asyncio
import hashlib
import io
import os
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VOICE_DIR = os.path.join(ROOT, "voice")
CACHE_DIR = os.path.join(VOICE_DIR, "cache")
MODEL_PATH = os.path.join(VOICE_DIR, "KratosOG", "Kratos150e.pth")
INDEX_PATH = os.path.join(VOICE_DIR, "KratosOG",
                          "added_IVF2519_Flat_nprobe_1_Kratos150e_v2.index")
PORT = 8125

# tuning: male source, pitch down for the deep Ghost-of-Sparta rumble.
# index OFF on purpose: profiled 28.8s -> 17.1s per render (likeness comes
# from the .pth model; the faiss index is only a small refinement).
PITCH = -4
F0_METHOD = "rmvpe"
TTS_VOICE = "en-US-ChristopherNeural"   # deep male neural voice as raw material

os.makedirs(CACHE_DIR, exist_ok=True)

_conv = None
_conv_lock = threading.Lock()


def log(msg):
    print(f"[kratos] {msg}", flush=True)


def get_converter():
    """Lazy-load the RVC converter once, thread-safe."""
    global _conv
    with _conv_lock:
        if _conv is None:
            from infer_rvc_python import BaseLoader
            log("loading Kratos model (CPU)...")
            t0 = time.time()
            c = BaseLoader(only_cpu=True, preload_models=True)
            c.apply_conf(
                tag="kratos",
                file_model=MODEL_PATH,
                file_index="",
                pitch_algo=F0_METHOD,
                pitch_lvl=PITCH,
                index_influence=0.0,
            )
            _conv = c
            log(f"model ready in {time.time() - t0:.1f}s")
        return _conv


async def _edge_tts(text):
    import edge_tts
    com = edge_tts.Communicate(text, voice=TTS_VOICE, rate="-8%")
    buf = io.BytesIO()
    async for chunk in com.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    if not buf.getvalue():
        raise RuntimeError("edge-tts empty")
    return buf.getvalue(), "mp3"


def _gTTS(text):
    from gtts import gTTS
    buf = io.BytesIO()
    gTTS(text=text, lang="en", tld="com").write_to_fp(buf)
    if not buf.getvalue():
        raise RuntimeError("gTTS empty")
    return buf.getvalue(), "mp3"


def _sapi(text):
    """Offline Windows speech -> wav. Always available; RVC makes it Kratos."""
    import subprocess
    ps = ("Add-Type -AssemblyName System.Speech; "
          "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
          "$v = $s.GetInstalledVoices() | Where-Object { $_.Enabled } | "
          "Sort-Object { if ($_.VoiceInfo.Name -match 'David|Mark|Male') {0} else {1} }; "
          "$s.SelectVoice($v[0].VoiceInfo.Name); "
          "$s.Rate = -2; "
          "$s.SetOutputToWaveFile($args[0]); "
          "$s.Speak($args[1]); $s.Dispose()")
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "sapi.wav")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps, out, text],
                       check=True, capture_output=True, timeout=60)
        data = open(out, "rb").read()
    if len(data) < 2000:
        raise RuntimeError("SAPI empty")
    return data, "wav"


TTS_SOURCES = [
    ("edge-tts", lambda t: asyncio.run(_edge_tts(t))),
    ("gTTS", _gTTS),
    ("sapi", _sapi),
]


def tts_audio(text):
    """Try free TTS sources in order -> (bytes, kind)."""
    last = None
    for name, fn in TTS_SOURCES:
        try:
            data, kind = fn(text)
            return data, kind, name
        except Exception as e:
            last = e
            log(f"tts source {name} failed: {e}")
    raise RuntimeError(f"all TTS sources failed: {last}")


def synthesize(text, dest_wav):
    """text -> TTS -> Kratos RVC -> dest_wav (blocking; run in thread)."""
    raw, kind, src = tts_audio(text)
    log(f"tts via {src} ({len(raw)} bytes, {kind})")

    with tempfile.TemporaryDirectory() as td:
        src_path = os.path.join(td, "src." + kind)
        with open(src_path, "wb") as f:
            f.write(raw)
        conv = get_converter()
        with _infer_lock:                      # warmup + requests share the model
            if os.path.isfile(dest_wav):
                return                         # another thread just rendered it
            conv(audio_files=[src_path], tag_list=["kratos"],
                 type_output=["wav"], show_progress=False, overwrite=True)
            outs = list(getattr(conv, "output_list", []) or [])
            if not outs or not os.path.isfile(outs[-1]):
                raise RuntimeError("RVC produced no output")
            data = open(outs[-1], "rb").read()
            if len(data) < 2000:
                raise RuntimeError("RVC output too small")
            with open(dest_wav, "wb") as f:    # write inside the lock so
                f.write(data)                  # waiters see a complete file


def cache_key(text):
    h = hashlib.sha1(text.encode("utf-8")).hexdigest()[:20]
    return os.path.join(CACHE_DIR, h + ".mp3")


_infer_lock = threading.Lock()


def warm_cache():
    """Pre-render every canned reply + question so replies play instantly."""
    replies = [
        "Hey. Phoenix at your service. I'm listening.",
        "I'm Phoenix. An autonomous agent built to rise, adapt and inspire.",
        "All systems nominal. Memory steady, wings warm, ring aligned.",
        "With pleasure. Watch this.",
        "I'd tell you a UDP joke, but you might not get it.",
        "Anytime. That's what I'm here for.",
        "Understood. I've logged that in working memory. Connect my API layer and I'll turn it into a plan.",
    ]
    questions = [
        "What should we tackle next?",
        "Shall I run a full system diagnostic?",
        "Want me to research anything on the web?",
        "Should I check your Oxy Shakti sensors?",
        "Anything on the robotics project you want to review?",
        "Need a status report on your current projects?",
        "Shall I write some code, or plan tomorrow's tasks?",
        "Want to hear what I learned while you were away?",
    ]
    done = 0
    for t in replies + questions:
        try:
            dest = cache_key(t)
            if not os.path.isfile(dest):
                synthesize(t, dest)
                done += 1
                log(f"warmed {done}/{len(replies) + len(questions)}")
        except Exception as e:
            log(f"warm failed for {t[:30]!r}: {e}")
    log(f"warmup complete ({done} new)")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            self._send(200, b"ok")
            return
        if u.path != "/speak":
            self._send(404, b"not found")
            return

        q = parse_qs(u.query)
        text = (q.get("text", [""])[0] or "").strip()[:400]
        if not text:
            self._send(400, b"missing text")
            return

        dest = cache_key(text)
        try:
            if not os.path.isfile(dest):
                log(f"synthesizing: {text[:60]!r}")
                t0 = time.time()
                synthesize(text, dest)
                log(f"done in {time.time() - t0:.1f}s")
            with open(dest, "rb") as f:
                data = f.read()
            self._send(200, data, "audio/mpeg")
        except Exception as e:
            traceback.print_exc()
            self._send(500, str(e).encode())


def main():
    if not os.path.isfile(MODEL_PATH):
        log(f"MODEL NOT FOUND: {MODEL_PATH}")
        log("unzip KratosOG.zip into voice/KratosOG/")
        sys.exit(1)
    # preload the model at boot so even the FIRST novel phrase never pays
    # the ~60s cold-start (otherwise only warmup would trigger the load)
    threading.Thread(target=get_converter, daemon=True).start()
    threading.Thread(target=warm_cache, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log(f"listening on http://127.0.0.1:{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
