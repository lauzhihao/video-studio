import os
import sys
import tempfile
import time
import threading
from pathlib import Path
from fastapi import FastAPI, HTTPException, Header, Response
from pydantic import BaseModel

os.environ["HF_HOME"] = "/opt/index-tts/.huggingface"
os.environ["HF_HUB_CACHE"] = "/opt/index-tts/checkpoints/hf_cache"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"

current_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(current_dir)
sys.path.append(os.path.join(current_dir, "indextts"))

from indextts.infer_v2 import IndexTTS2

app = FastAPI(title="IndexTTS2 Speech API")

print("[*] Initializing IndexTTS2 on RTX 5060 (FP16)...", flush=True)
tts = IndexTTS2(
    model_dir=os.path.join(current_dir, "checkpoints"),
    cfg_path=os.path.join(current_dir, "checkpoints", "config.yaml"),
    use_fp16=True,
)
print("[+] IndexTTS2 loaded successfully and ready for inference!", flush=True)

inference_lock = threading.Lock()
PROMPTS_DIR = Path(current_dir) / "prompts"
EXAMPLES_DIR = Path(current_dir) / "examples"

def resolve_prompt(voice: str) -> Path:
    candidates = [
        PROMPTS_DIR / f"{voice}.wav",
        PROMPTS_DIR / f"{voice}.mp3",
        PROMPTS_DIR / f"{voice}.flac",
        EXAMPLES_DIR / f"{voice}.wav",
        EXAMPLES_DIR / f"{voice}.mp3",
    ]
    for c in candidates:
        if c.is_file():
            return c
    fallback = PROMPTS_DIR / "matrix_female.wav"
    if fallback.is_file():
        return fallback
    prompts = list(PROMPTS_DIR.glob("*.wav")) + list(PROMPTS_DIR.glob("*.mp3"))
    if prompts:
        return prompts[0]
    raise FileNotFoundError(f"No prompt audio available for voice {voice}")

class SpeechRequest(BaseModel):
    model: str = "indextts2"
    input: str
    voice: str = "matrix_female"
    speed: float = 1.0

@app.get("/health")
def health():
    return {"status": "ok", "model": "indextts2", "device": "cuda:0"}

@app.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "indextts2", "object": "model", "owned_by": "indextts"}
        ]
    }

@app.post("/v1/audio/speech")
def audio_speech(req: SpeechRequest):
    text = req.input.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Text input is empty")

    prompt_path = resolve_prompt(req.voice)

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name

    try:
        t0 = time.time()
        with inference_lock:
            tts.infer(
                spk_audio_prompt=str(prompt_path),
                text=text,
                output_path=tmp_path,
                verbose=False,
            )
        elapsed = time.time() - t0
        with open(tmp_path, "rb") as f:
            audio_data = f.read()

        print(f"[API] Synthesized '{text[:40]}...' ({len(audio_data)}B, {elapsed:.2f}s, voice: {req.voice})", flush=True)
        return Response(content=audio_data, media_type="audio/wav")
    except Exception as e:
        print(f"[API ERROR] Synthesis failed: {e}", flush=True)
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=7861)
