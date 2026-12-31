"""Speech-model choices shared by setup, the GUI and MCP.

Download sizes are decimal. Runtime packages are extra. Older entries remain
readable for existing settings and previous transcript records.
"""
from __future__ import annotations

DEFAULT_MODEL = 'small-q8'
MODELS = {
    'small-q8': {'size':'264 MB','bytes':264464607,'description':'Low memory. Multilingual whisper.cpp Small Q8.'},
    'turbo-q5': {'size':'574 MB','bytes':574041195,'description':'High accuracy. Multilingual whisper.cpp Large v3 Turbo Q5.'},
    'tiny': {'repo': 'Systran/faster-whisper-tiny', 'size': '78 MB', 'bytes': 78_200_000,
             'description': 'Fastest, lowest accuracy. Useful for rough drafts of clear speech.'},
    'base': {'repo': 'Systran/faster-whisper-base', 'size': '148 MB', 'bytes': 148_000_000,
             'description': 'Fast CPU transcription; more mistakes than small on difficult speech.'},
    'small': {'repo': 'Systran/faster-whisper-small', 'size': '486 MB', 'bytes': 486_000_000,
              'description': 'Previously installed Faster-Whisper Small.'},
    'medium': {'repo': 'Systran/faster-whisper-medium', 'size': '1.53 GB', 'bytes': 1_530_000_000,
               'description': 'Accuracy-oriented upgrade; substantially more CPU work and memory than small.'},
    'distil-large-v3': {'repo': 'Systran/faster-distil-whisper-large-v3', 'size': '1.52 GB', 'bytes': 1_520_000_000,
                        'english_only': True,
                        'description': 'English only. Distilled large model with a faster decoder; still a large encoder.'},
    'large-v3-turbo': {'repo': 'mobiuslabsgmbh/faster-whisper-large-v3-turbo', 'size': '1.62 GB', 'bytes': 1_620_000_000,
                       'description': 'Turbo uses more RAM/VRAM than small, not just disk. Fast on supported GPUs; CPU speed depends on hardware.'},
    'large-v3': {'repo': 'Systran/faster-whisper-large-v3', 'size': '3.09 GB', 'bytes': 3_090_000_000,
                 'description': 'Full multilingual large model. Highest compute/storage cost; not the default for CPU laptops.'},
}


def validate_model(name: str) -> str:
    if name not in MODELS:
        raise ValueError('Choose a supported speech model: ' + ', '.join(MODELS))
    return name


def description(name: str) -> str:
    model = MODELS[validate_model(name)]
    language = 'English only' if model.get('english_only') else 'Multilingual'
    return f"{name} · {model['size']} download · {language}. {model['description']}"
