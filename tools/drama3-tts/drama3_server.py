"""Fish Audio Drama 3 (MLX, 8bit) TTS HTTP API server.

Mirrors the Fish S2 Pro server API on port 8899:
  GET  /health
  GET  /voices
  POST /synthesize  {"text": ..., "speaker": <voice_name>, "delivery": ...} -> audio/wav

MLX GPU streams are thread-bound, so all model work runs on ONE dedicated
worker thread. FastAPI endpoints submit jobs to a queue and wait for results.

Run:
    ~/poc-drama3/mlx-audio-venv/bin/uvicorn drama3_server:app --host 0.0.0.0 --port 8899
"""
import io
import json
import os
import queue
import threading
import time
import traceback

import numpy as np
import soundfile as sf
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

MODEL_ID = os.environ.get("DRAMA3_MODEL", "mlx-community/fish-audio-drama-3-8bit")
WORK = os.path.expanduser("~/apps/fish-s2-pro")
_refs = json.load(open(os.path.join(WORK, "ref_texts.json"), encoding="utf-8"))

# Same voice mapping as the Fish S2 Pro server (~/apps/fish-s2-pro/server.py).
_VOICES = {
    "male": (os.path.join(WORK, "ref_male.wav"), _refs["male"]),
    "female": (os.path.join(WORK, "ref_female_inoue_b4.wav"), _refs["female"]),
    "morigawa": (os.path.join(WORK, "ref_morigawa.wav"), _refs["morigawa"]),
    "ando_momo": (os.path.join(WORK, "ref_female_ando_momo.wav"), _refs["ando_momo"]),
    "watanabe_rumi": (os.path.join(WORK, "ref_female_watanabe_rumi_v3.wav"), _refs["watanabe_rumi"]),
    "tahara_momoko": (os.path.join(WORK, "ref_female_tahara_momoko.wav"), _refs["tahara_momoko"]),
    "yamamoto_yukino": (os.path.join(WORK, "ref_female_yamamoto_yukino.wav"), _refs["yamamoto_yukino"]),
    "ejima_aeri": (os.path.join(WORK, "ref_female_ejima_aeri.wav"), _refs["ejima_aeri"]),
    "risa_shachiku": (os.path.join(WORK, "ref_female_risa_shachiku.wav"), _refs["risa_shachiku"]),
    "karigawa": (os.path.join(WORK, "ref_female_karigawa.wav"), _refs["karigawa"]),
    "yamada_kitchen": (os.path.join(WORK, "ref_female_yamada_kitchen.wav"), _refs["yamada_kitchen"]),
    "azuki": (os.path.join(WORK, "ref_female_azuki.wav"), _refs["azuki"]),
    "tsumimi": (os.path.join(WORK, "ref_female_tsumimi.wav"), _refs["tsumimi"]),
    "takemata": (os.path.join(WORK, "ref_female_takemata.wav"), _refs["takemata"]),
    "nakahara": (os.path.join(WORK, "ref_female_nakahara.wav"), _refs["nakahara"]),
    "akimoto_yuri": (os.path.join(WORK, "ref_female_akimoto_yuri.wav"), _refs["akimoto_yuri"]),
    "shiraito_yumeno": (os.path.join(WORK, "ref_female_shiraito_yumeno.wav"), _refs["shiraito_yumeno"]),
    "fukada": (os.path.join(WORK, "ref_female_fukada.wav"), _refs["fukada"]),
    "uozumi": (os.path.join(WORK, "ref_female_uozumi.wav"), _refs["uozumi"]),
    "hiroyuki": (os.path.join(WORK, "ref_hiroyuki.wav"), _refs["hiroyuki"]),
    "hanazawa_kana": (os.path.join(WORK, "ref_female_hanazawa_kana.wav"), _refs["hanazawa_kana"]),
    "shibuya_nagisa": (os.path.join(WORK, "ref_female_shibuya_nagisa.wav"), _refs["shibuya_nagisa"]),
    "nojima_sakiko": (os.path.join(WORK, "ref_female_nojima_sakiko.wav"), _refs["nojima_sakiko"]),
    "souda_natsuki": (os.path.join(WORK, "ref_female_souda_natsuki.wav"), _refs["souda_natsuki"]),
}

_jobq: "queue.Queue" = queue.Queue()
_ready = threading.Event()
_failed = threading.Event()
_load_error: list = []


def _model_worker():
    """Owns the MLX model. All generate() calls happen here."""
    from mlx_audio.tts.utils import load_model

    try:
        model = load_model(MODEL_ID)
    except Exception as exc:  # noqa: BLE001 - signal startup failure to main thread
        # Do not leave a zombie uvicorn process behind: the main thread
        # checks _failed and raises, so the process exits and launchd
        # (KeepAlive) restarts it instead of serving "loading" forever.
        print(f"Drama 3 model load failed: {exc!r}", flush=True)
        traceback.print_exc()
        _load_error.append(exc)
        _failed.set()
        return
    print(f"Drama 3 model loaded: {MODEL_ID} sample_rate={model.sample_rate}", flush=True)
    _ready.set()
    while True:
        speaker, text, done, holder, errbox = _jobq.get()
        try:
            ref_audio, ref_text = _VOICES[speaker]
            parts, sr = [], None
            for result in model.generate(text, ref_audio=ref_audio, ref_text=ref_text, stream=False):
                audio = result.audio
                if audio is None or (hasattr(audio, "size") and audio.size == 0):
                    continue
                parts.append(np.asarray(audio, dtype=np.float32))
                sr = result.sample_rate
            if not parts or sr is None:
                raise RuntimeError("Drama 3 returned no audio")
            holder.append((np.concatenate(parts), sr))
        except Exception as exc:  # noqa: BLE001 - relay to endpoint
            errbox.append(exc)
        finally:
            done.set()


threading.Thread(target=_model_worker, daemon=True).start()
# Block startup until the model is ready. On load failure / timeout, raise
# so the process exits and launchd KeepAlive restarts it; never serve
# indefinitely with _ready unset.
# Poll both events: _ready.wait() alone would sleep the full 600s even
# after a load failure, delaying the exit (and launchd restart) needlessly.
_deadline = time.monotonic() + 600
while not _ready.is_set() and not _failed.is_set() and time.monotonic() < _deadline:
    _ready.wait(timeout=1.0)
if not _ready.is_set():
    if _load_error:
        raise RuntimeError(f"Drama 3 model load failed: {_load_error[0]!r}")
    raise RuntimeError("model worker failed to become ready within 600s")


def _wav_bytes(wave, sr):
    buf = io.BytesIO()
    sf.write(buf, wave, sr, format="WAV", subtype="PCM_16")
    return buf.getvalue()


class SynthRequest(BaseModel):
    text: str
    speaker: str = "male"
    delivery: str = "neutral"


app = FastAPI(title="Drama 3 TTS")


@app.get("/health")
def health():
    return {"status": "ok" if _ready.is_set() else "loading", "model": MODEL_ID}


@app.get("/voices")
def voices():
    return {"voices": sorted(_VOICES)}


@app.post("/synthesize")
def synthesize(req: SynthRequest):
    if req.speaker not in _VOICES:
        raise HTTPException(status_code=422, detail=f"unknown speaker: {req.speaker}")
    if not req.text or not req.text.strip():
        raise HTTPException(status_code=422, detail="text must not be empty")
    if not _ready.wait(timeout=600):
        raise HTTPException(status_code=503, detail="model not loaded yet")
    done, holder, errbox = threading.Event(), [], []
    _jobq.put((req.speaker, req.text, done, holder, errbox))
    if not done.wait(timeout=900):
        raise HTTPException(status_code=504, detail="synthesis timed out")
    if errbox:
        raise HTTPException(status_code=500, detail=str(errbox[0]))
    wave, sr = holder[0]
    return Response(
        _wav_bytes(wave, sr),
        media_type="audio/wav",
        headers={"X-Audio-Duration-Sec": f"{len(wave) / sr:.3f}"},
    )
