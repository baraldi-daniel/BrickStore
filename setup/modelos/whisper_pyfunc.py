"""
🎙️ Whisper (speech-to-text) como modelo MLflow pyfunc, servido no Model Serving (etapa setup/02b_whisper).

Motor: **faster-whisper** (CTranslate2) com o modelo *large-v3-turbo*. Em CPU roda quantizado em int8, várias vezes mais
rápido que o transformers com a mesma qualidade; com GPU usa float16. Não precisa de ffmpeg.

Entrada:  DataFrame com a coluna `audio` = conteúdo do arquivo (WAV, MP3, FLAC ou OGG) em base64.
Saída:    lista de dicionários {"texto": "...", "duracao_seg": 12.3}.

Para acertar os termos da loja ("linho laranja", "camisa social", "troca"), a transcrição recebe um VOCABULÁRIO como
contexto inicial (initial_prompt) e corta os silêncios (VAD).
"""
import base64
import io
import os

import mlflow
import numpy as np

VOCABULARIO = ("Atendimento da loja. Troca, devolução, garantia, pedido, entrega, sacola. Camisa social, camiseta, "
               "linho, algodão, viscose, laranja, vermelha, azul-marinho, preto, branco, tênis, boné, cadeira gamer, "
               "headset, sofá, poltrona.")


class Whisper(mlflow.pyfunc.PythonModel):
    IDIOMA = "pt"

    def load_context(self, context):
        import ctranslate2
        from faster_whisper import WhisperModel
        gpu = ctranslate2.get_cuda_device_count() > 0
        self.modelo = WhisperModel(context.artifacts["modelo"], device="cuda" if gpu else "cpu",
                                   compute_type="float16" if gpu else "int8", cpu_threads=os.cpu_count() or 4)

    @staticmethod
    def _pcm16k(dados: bytes) -> tuple[np.ndarray, float]:
        import soundfile as sf
        audio, taxa = sf.read(io.BytesIO(dados), dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)                                   # mono
        duracao = len(audio) / float(taxa)
        if taxa != 16000:                                            # reamostragem linear (suficiente para fala)
            n = int(round(duracao * 16000))
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio).astype("float32")
        return audio, duracao

    def predict(self, context, model_input, params=None):
        saida = []
        for b64 in list(model_input["audio"]):
            audio, duracao = self._pcm16k(base64.b64decode(b64))
            # rápido: decodificação gulosa (beam 1), sem timestamps, cortando silêncios; o vocabulário guia os termos da loja
            trechos, _info = self.modelo.transcribe(audio, language=self.IDIOMA, task="transcribe", beam_size=1,
                                                    best_of=1, temperature=0.0, without_timestamps=True,
                                                    vad_filter=True, initial_prompt=VOCABULARIO,
                                                    condition_on_previous_text=False)
            texto = " ".join(t.text.strip() for t in trechos).strip()
            saida.append({"texto": texto, "duracao_seg": round(duracao, 1)})
        return saida


mlflow.models.set_model(Whisper())
