import os
import hashlib
import time
import torch
import soundfile as sf
from pathlib import Path

CACHE_DIR = Path("audio_cache")
CACHE_DIR.mkdir(exist_ok=True)

class LocalTTS:
    def __init__(self):
        self.device = torch.device('cuda' if torch.cuda.is_available() else 'cpu')
        self.model, _ = torch.hub.load(
            repo_or_dir='snakers4/silero-models',
            model='silero_tts',
            language='en',
            speaker='v3_en'
        )
        self.model.to(self.device)
        # Доступные голоса в v3_en: en_0 .. en_117 (en_0, en_21, en_45 звучат очень чисто)
        self.speaker = 'en_21'
        self.sample_rate = 48000

    def get_audio_path(self, text: str, word_id: int) -> str:
        """Генерирует аудиофайл и кэширует его, чтобы не тратить ресурсы повторно."""
        text_hash = hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]
        file_path = CACHE_DIR / f"word_{word_id}_{text_hash}.ogg"
        if file_path.exists():
            return str(file_path)

        # Замедляем темп чуть-чуть через SSML, чтобы слово чётко расслышалось
        ssml_text = f'<speak><prosody rate="60%">{text}</prosody></speak>'
        audio = self.model.apply_tts(
            ssml_text=ssml_text,
            speaker=self.speaker,
            sample_rate=self.sample_rate
        )
        sf.write(str(file_path), audio.numpy(), self.sample_rate, format='OGG', subtype='OPUS')
        return str(file_path)

# Инициализируем один раз при старте
tts = LocalTTS()