"""Transcribes files with OpenAI Whisper; run by run.py in an interpreter that has it.

Usage: whisper_worker.py SIZE FILE... It refuses to download a missing model.
"""

import json
import os
import sys
import time


# Load the model once, then print one JSON line per file.
def main():
    size, files = sys.argv[1], sys.argv[2:]
    weights = os.path.expanduser(f"~/.cache/whisper/{size}.pt")
    if not os.path.exists(weights):
        sys.exit(f"{weights} is not installed")
    import whisper

    started = time.monotonic()
    model = whisper.load_model(weights, device="cpu")
    print(json.dumps({"load_seconds": round(time.monotonic() - started, 1)}), flush=True)
    for path in files:
        started = time.monotonic()
        text = model.transcribe(path, fp16=False, temperature=0)["text"]
        print(json.dumps({"file": path, "seconds": round(time.monotonic() - started, 2), "text": text}), flush=True)


if __name__ == "__main__":
    main()
