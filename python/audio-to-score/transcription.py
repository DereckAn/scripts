"""The ByteDance piano transcription model, shared by Convert (piano.py) and Add Recording
(recording_sync.py). A global in piano.py isn't shared: `python piano.py` runs it as __main__,
so `import piano` elsewhere loads a second copy of the module and of the model."""
import threading

_model, _lock = None, threading.Lock()


def bytedance():
    """The model, loaded on first use (a few seconds and several hundred MB), then reused."""
    global _model
    with _lock:
        if _model is None:
            import torch
            from piano_transcription_inference import PianoTranscription
            _model = PianoTranscription(device=torch.device("cpu"))
    return _model
