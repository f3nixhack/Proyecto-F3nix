import io
import re
import time
import wave
import logging
import threading
from typing import Optional, Callable, List
import pyaudio
import speech_recognition as sr

logger = logging.getLogger(__name__)


class SystemAudioListener:
    """
    Escucha y captura audio del sistema (videos, YouTube, reuniones) en duración libre
    (clic para iniciar, clic para detener — hasta 15 minutos) usando Mezcla Estéreo o micrófono.
    Transcribe en ultra-alta velocidad con Groq Whisper Large v3 Turbo (con fallback Google STT),
    genera resumen ejecutivo en viñetas y extrae tareas accionables automáticamente.
    """
    def __init__(self, ai_engine=None, groq_api_key: Optional[str] = None, task_manager=None):
        self.ai = ai_engine
        self.groq_api_key = groq_api_key
        self.task_manager = task_manager or (getattr(ai_engine, "task_manager", None) if ai_engine else None)
        self.is_recording = False
        self._stop_requested = False
        self._thread: Optional[threading.Thread] = None

        self.sample_rate = 16000
        self.channels = 1
        self.chunk_size = 1024
        self.audio_format = pyaudio.paInt16

    def _get_active_groq_key(self) -> Optional[str]:
        if self.ai and getattr(self.ai, "local_only_mode", False):
            return None
        if self.groq_api_key:
            return self.groq_api_key
        if self.ai and getattr(self.ai, "groq_api_key", None) and getattr(self.ai, "groq_enabled", False):
            return self.ai.groq_api_key
        return None

    def find_best_input_device(self) -> Optional[int]:
        """Detecta 'Mezcla estéreo' / loopback si está habilitada; de lo contrario usa micrófono por defecto."""
        p = pyaudio.PyAudio()
        best_idx = None
        try:
            for i in range(p.get_device_count()):
                dev = p.get_device_info_by_index(i)
                name = dev.get("name", "").lower()
                inputs = dev.get("maxInputChannels", 0)
                if inputs > 0:
                    if "mezcla" in name or "stereo" in name or "loopback" in name:
                        best_idx = i
                        break
        except Exception as e:
            logger.debug(f"Error enumerando dispositivos de audio: {e}")
        finally:
            p.terminate()
        return best_idx

    def start_listen_and_summarize(
        self,
        duration: int = 900,
        on_status: Optional[Callable[[str], None]] = None,
        on_summary_ready: Optional[Callable[[str], None]] = None,
        on_finish: Optional[Callable[[], None]] = None,
        on_tasks_added: Optional[Callable[[List[str]], None]] = None
    ):
        """
        Inicia la grabación libre en segundo plano (hasta `duration` segundos; por defecto 15 min).
        El usuario puede detener en cualquier momento llamando a `.stop()`.
        """
        if self.is_recording:
            return

        self._stop_requested = False
        self.is_recording = True

        self._thread = threading.Thread(
            target=self._worker,
            args=(duration, on_status, on_summary_ready, on_finish, on_tasks_added),
            daemon=True
        )
        self._thread.start()

    def stop(self):
        """Detiene la grabación y dispara de inmediato la transcripción y resumen."""
        self._stop_requested = True

    def _build_wav_bytes(self, raw_pcm: bytes) -> io.BytesIO:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(2)  # 16-bit
            wf.setframerate(self.sample_rate)
            wf.writeframes(raw_pcm)
        buf.seek(0)
        return buf

    def _transcribe_groq_whisper_chunks(self, raw_pcm: bytes, api_key: str) -> str:
        """
        Transcribe audio de hasta 15 min usando Groq Whisper Large v3 Turbo,
        dividiendo automáticamente en bloques seguros de ~5 minutos (~9.6 MB cada uno).
        """
        import requests
        # 16000 samples/s * 2 bytes * 300s (5 min) = 9,600,000 bytes (~9.2 MB, muy debajo del límite de 25 MB)
        chunk_bytes = self.sample_rate * 2 * 300
        parts: List[str] = []
        offset = 0
        total = len(raw_pcm)

        while offset < total:
            segment = raw_pcm[offset: offset + chunk_bytes]
            offset += chunk_bytes
            if len(segment) < 3200:  # < 0.1s
                continue

            wav_buf = self._build_wav_bytes(segment)
            r = requests.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": ("meeting.wav", wav_buf, "audio/wav")},
                data={"model": "whisper-large-v3-turbo"},
                timeout=30.0
            )
            if r.status_code == 200:
                txt = (r.json().get("text") or "").strip()
                if txt:
                    parts.append(txt)
            else:
                logger.warning(f"Groq Whisper meeting HTTP {r.status_code}: {r.text[:160]}")
                return ""

        return " ".join(parts).strip()

    def _transcribe_audio(self, raw_pcm: bytes) -> str:
        """Transcribe primero con Groq Whisper Large v3 Turbo y hace fallback a Google STT."""
        api_key = self._get_active_groq_key()
        if api_key:
            try:
                groq_txt = self._transcribe_groq_whisper_chunks(raw_pcm, api_key)
                if groq_txt:
                    logger.info(f"Reunión/video transcrito con Groq Whisper ({len(groq_txt)} chars).")
                    return groq_txt
            except Exception as e:
                logger.warning(f"Groq Whisper falló en reunión, usando Google STT fallback: {e}")

        # Fallback: Google STT (limitado a los últimos 45s si el audio es muy largo)
        max_google_bytes = self.sample_rate * 2 * 45
        wav_buf = self._build_wav_bytes(raw_pcm[-max_google_bytes:])
        recognizer = sr.Recognizer()
        try:
            with sr.AudioFile(wav_buf) as source:
                audio_data = recognizer.record(source)
                return recognizer.recognize_google(audio_data, language="es-ES")
        except sr.UnknownValueError:
            return ""
        except Exception as e:
            logger.error(f"Google STT fallback falló: {e}")
            return ""

    def summarize_transcript(self, transcribed_text: str, on_tasks_added: Optional[Callable[[List[str]], None]] = None) -> str:
        """Genera resumen en 3 puntos + conclusión + extracción automática de tareas [TAREA: ...]."""
        summary_prompt = (
            "Eres F3NIX. Analiza la siguiente transcripción de un video o reunión y genera un resumen ejecutivo "
            "conciso en español:\n\n"
            f"«{transcribed_text[:6000]}»\n\n"
            "Formato requerido:\n"
            "• [Punto clave 1]\n"
            "• [Punto clave 2]\n"
            "• [Punto clave 3]\n"
            "Conclusión: [1 frase directa]\n"
            "Si se mencionaron compromisos, pendientes o tareas accionables, añádelos al final usando exactamente:\n"
            "[TAREA: descripción concreta del pendiente]"
        )

        summary = ""
        try:
            if self.ai:
                if hasattr(self.ai, "_quick_groq_or_local"):
                    summary = self.ai._quick_groq_or_local(
                        "Eres F3NIX, experto en sintetizar reuniones y videos en español con máxima claridad.",
                        summary_prompt,
                        max_tokens=500,
                        temperature=0.3
                    ) or ""
                if not summary:
                    summary = self.ai.chat(summary_prompt)
            else:
                summary = f"Transcripción:\n{transcribed_text}"
        except Exception as ai_err:
            logger.error(f"Error generando resumen con IA: {ai_err}")
            summary = f"Transcripción detectada:\n{transcribed_text}"

        # Extraer tareas accionables [TAREA: ...] y cargarlas en TaskManager
        extracted_tasks = re.findall(r'\[TAREA:\s*([^\]]+)\]', summary, flags=re.IGNORECASE)
        added_tasks: List[str] = []
        if extracted_tasks and self.task_manager:
            for tk in extracted_tasks[:5]:
                clean_tk = tk.strip()
                if clean_tk:
                    self.task_manager.add_task(f"🎧 {clean_tk}")
                    added_tasks.append(clean_tk)
            if added_tasks and on_tasks_added:
                try:
                    on_tasks_added(added_tasks)
                except Exception:
                    pass

        # Limpiar etiquetas crudas [TAREA: ...] para presentar un resumen limpio
        display_summary = re.sub(r'\[TAREA:\s*([^\]]+)\]', r'☑️ Tarea añadida: \1', summary, flags=re.IGNORECASE).strip()
        return display_summary

    def _worker(
        self,
        duration: int,
        on_status: Optional[Callable[[str], None]],
        on_summary_ready: Optional[Callable[[str], None]],
        on_finish: Optional[Callable[[], None]],
        on_tasks_added: Optional[Callable[[List[str]], None]]
    ):
        p = pyaudio.PyAudio()
        dev_idx = self.find_best_input_device()
        frames = []
        t_start = time.time()
        last_tick = 0

        try:
            if on_status:
                on_status("🎧 Grabando audio (libre hasta 15m)... Tocá 🎧 de nuevo para detener y resumir.")

            stream_kwargs = {
                "format": self.audio_format,
                "channels": self.channels,
                "rate": self.sample_rate,
                "input": True,
                "frames_per_buffer": self.chunk_size
            }
            if dev_idx is not None:
                stream_kwargs["input_device_index"] = dev_idx

            stream = p.open(**stream_kwargs)

            total_chunks = int((self.sample_rate / self.chunk_size) * duration)
            for _ in range(total_chunks):
                if self._stop_requested:
                    break
                data = stream.read(self.chunk_size, exception_on_overflow=False)
                frames.append(data)

                elapsed_sec = int(time.time() - t_start)
                if elapsed_sec >= last_tick + 5:
                    last_tick = elapsed_sec
                    mins, secs = divmod(elapsed_sec, 60)
                    if on_status:
                        on_status(f"🎧 Grabando ({mins:02d}:{secs:02d})... Tocá 🎧 para detener y resumir.")

            stream.stop_stream()
            stream.close()
        except Exception as e:
            logger.error(f"Error grabando audio del sistema: {e}")
            if on_status:
                on_status(f"Error grabando audio: {e}")
            if on_finish:
                on_finish()
            self.is_recording = False
            p.terminate()
            return
        finally:
            p.terminate()

        self.is_recording = False

        if not frames or len(frames) < 12:
            if on_status:
                on_status("No se capturó suficiente audio.")
            if on_finish:
                on_finish()
            return

        if on_status:
            on_status("⚡ Transcribiendo con Groq Whisper...")

        raw_pcm = b"".join(frames)
        transcribed_text = self._transcribe_audio(raw_pcm)

        if not transcribed_text:
            msg = "No se detectaron voces o palabras claras en el audio."
            if on_status:
                on_status(msg)
            if on_summary_ready:
                on_summary_ready(msg)
            if on_finish:
                on_finish()
            return

        if on_status:
            on_status("🧠 Resumiendo reunión y detectando tareas...")

        try:
            summary = self.summarize_transcript(transcribed_text, on_tasks_added=on_tasks_added)
            if on_summary_ready:
                on_summary_ready(summary)
        finally:
            if on_finish:
                on_finish()
