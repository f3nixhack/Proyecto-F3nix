import os
import re
import asyncio
import tempfile
import threading
import logging
from typing import Optional, Callable
import edge_tts

# Ocultar mensaje de bienvenida de pygame en consola
os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
import pygame

logger = logging.getLogger(__name__)

AVAILABLE_VOICES = {
    "es-AR-TomasNeural": "Tomás (Argentina - Masculino)",
    "es-AR-ElenaNeural": "Elena (Argentina - Femenino)",
    "es-MX-JorgeNeural": "Jorge (México - Masculino)",
    "es-ES-AlvaroNeural": "Álvaro (España - Masculino)",
    "es-ES-ElviraNeural": "Elvira (España - Femenino)",
    "es-MX-DaliaNeural": "Dalia (México - Femenino)"
}

class VoiceSpeaker:
    """
    Motor de síntesis de voz (TTS) ultranatural en español usando edge-tts
    y reproducción oculta mediante pygame.mixer, con fallback automático 100% offline
    usando Windows SAPI5 (Sabina / Helena) si no hay conexión o en Modo Solo Local.
    """
    def __init__(self, voice: str = "es-MX-JorgeNeural", rate: str = "+18%", offline_only: bool = False):
        self.voice = voice
        self.rate = rate
        self.offline_only = bool(offline_only)
        self.is_speaking = False
        self._stop_requested = False
        self._lock = threading.Lock()
        self.on_speech_started: Optional[Callable[[str], None]] = None
        self.on_speech_finished: Optional[Callable[[], None]] = None
        self._init_mixer()

    def set_offline_only(self, enabled: bool):
        """Activa o desactiva síntesis 100% offline (Windows SAPI5)."""
        self.offline_only = bool(enabled)
        logger.info(f"VoiceSpeaker: Modo Offline SAPI5 {'ACTIVADO' if self.offline_only else 'DESACTIVADO (Edge-TTS + Fallback SAPI5)'}")

    def _speak_sapi5(self, clean_text: str) -> bool:
        """
        Síntesis de voz 100% local/offline mediante Windows SAPI5 (COM).
        Soporta cancelación instantánea via self._stop_requested.
        """
        if not clean_text or self._stop_requested:
            return False
        com_initialized = False
        try:
            import pythoncom
            pythoncom.CoInitialize()
            com_initialized = True
        except Exception:
            pass
        try:
            import win32com.client
            sp = win32com.client.Dispatch("SAPI.SpVoice")
            # Seleccionar automáticamente una voz en español si está instalada (Sabina / Helena)
            try:
                voices = sp.GetVoices()
                for i in range(voices.Count):
                    v = voices.Item(i)
                    desc = str(v.GetDescription()).lower()
                    if "spanish" in desc or "español" in desc or "sabina" in desc or "helena" in desc:
                        sp.Voice = v
                        break
            except Exception:
                pass
            sp.Rate = 2  # Ritmo conversacional ágil
            # SVSFlagsAsync = 1 para poder interrumpir limpiamente si se pulsa Esc / stop()
            sp.Speak(clean_text, 1)
            while not sp.WaitUntilDone(60):
                if self._stop_requested:
                    # SVSFPurgeBeforeSpeak = 2 | SVSFlagsAsync = 1
                    sp.Speak("", 3)
                    break
            return True
        except Exception as e:
            logger.error(f"Error en fallback de voz offline Windows SAPI5: {e}")
            return False
        finally:
            if com_initialized:
                try:
                    import pythoncom
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    @property
    def current_voice(self) -> str:
        """Devuelve el identificador de voz activo."""
        return self.voice

    @current_voice.setter
    def current_voice(self, val: str):
        self.voice = val

    def set_voice(self, voice_name: str):
        """Cambia el identificador de voz para síntesis."""
        self.voice = voice_name
        logger.info(f"Voz cambiada a: {voice_name}")

    def set_rate(self, rate: str):
        """Cambia la velocidad de síntesis de voz (ej. '+18%')."""
        self.rate = rate
        logger.info(f"Velocidad de voz ajustada a: {rate}")

    def _init_mixer(self):
        try:
            if not pygame.mixer.get_init():
                pygame.mixer.init()
        except Exception as e:
            logger.error(f"Error inicializando pygame.mixer: {e}")

    @staticmethod
    def clean_text_for_speech(text: str) -> str:
        """
        Limpia bloques de código, URLs, markdown y caracteres especiales
        para que la lectura hablada sea natural y fluida.
        """
        # Eliminar bloques de pensamiento <think>...</think>
        text = re.sub(r'<think>[\s\S]*?</think>', ' ', text, flags=re.IGNORECASE)
        # Eliminar bloques de código ```...```
        text = re.sub(r'```[\s\S]*?```', ' [Código omitido en audio] ', text)
        # Eliminar código en línea `...`
        text = re.sub(r'`([^`]+)`', r'\1', text)
        # Eliminar enlaces markdown [texto](url)
        text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)
        # Eliminar encabezados y negritas/cursivas
        text = re.sub(r'[#*_~>]+', '', text)
        # Limpiar múltiples saltos de línea y espacios redundantes
        text = re.sub(r'\s+', ' ', text).strip()
        return text

    async def _generate_audio_file(self, clean_text: str, output_path: str, voice: Optional[str] = None):
        """Genera el archivo MP3 mediante edge-tts de forma asíncrona a velocidad acelerada."""
        active_voice = voice or self.voice
        communicate = edge_tts.Communicate(clean_text, active_voice, rate=self.rate)
        await communicate.save(output_path)

    def speak(self, text: str, voice: Optional[str] = None, on_start: Optional[Callable[[], None]] = None, on_finish: Optional[Callable[[], None]] = None):
        """
        Sintetiza y reproduce el texto en un hilo de ejecución independiente con soporte para voz personalizada.
        """
        thread = threading.Thread(target=self._speak_worker, args=(text, voice, on_start, on_finish), daemon=True)
        thread.start()

    def speak_wait(self, text: str, voice: Optional[str] = None, check_cancelled: Optional[Callable[[], bool]] = None):
        """
        Sintetiza y reproduce el texto, esperando de forma síncrona en el hilo actual a que termine o se cancele.
        Ideal para narrar debates turno a turno secuencialmente.
        """
        import time
        done_event = threading.Event()
        self.speak(text, voice=voice, on_finish=done_event.set)
        while not done_event.is_set():
            if check_cancelled and check_cancelled():
                self.stop()
                break
            time.sleep(0.05)

    def _speak_worker(self, text: str, voice: Optional[str] = None, on_start: Optional[Callable[[], None]] = None, on_finish: Optional[Callable[[], None]] = None):
        with self._lock:
            clean = self.clean_text_for_speech(text)
            if not clean:
                if on_finish:
                    on_finish()
                return

            self._stop_requested = False
            self.is_speaking = True

            if self.on_speech_started:
                try:
                    self.on_speech_started(clean)
                except Exception:
                    pass

            if on_start:
                try:
                    on_start()
                except Exception as e:
                    logger.error(f"Error en callback on_start: {e}")

            temp_audio_file = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
            temp_path = temp_audio_file.name
            temp_audio_file.close()

            try:
                used_offline = False
                if self.offline_only:
                    used_offline = self._speak_sapi5(clean)
                else:
                    try:
                        # Generar archivo de audio con edge-tts usando la voz asignada
                        asyncio.run(self._generate_audio_file(clean, temp_path, voice=voice))
                    except Exception as edge_err:
                        logger.warning(f"Edge-TTS falló ({edge_err}); usando fallback offline Windows SAPI5.")
                        used_offline = self._speak_sapi5(clean)

                if self._stop_requested or used_offline:
                    return

                # Reproducir usando pygame
                pygame.mixer.music.load(temp_path)
                pygame.mixer.music.play()

                while pygame.mixer.music.get_busy() and not self._stop_requested:
                    pygame.time.Clock().tick(20)

                if self._stop_requested:
                    pygame.mixer.music.stop()

            except Exception as e:
                logger.error(f"Error durante síntesis o reproducción de audio: {e}")
            finally:
                self.is_speaking = False
                try:
                    pygame.mixer.music.unload()
                except Exception:
                    pass
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except Exception:
                        pass

                if on_finish:
                    try:
                        on_finish()
                    except Exception as e:
                        logger.error(f"Error en callback on_finish: {e}")

                if self.on_speech_finished:
                    try:
                        self.on_speech_finished()
                    except Exception:
                        pass

    def speak_stream(
        self,
        sentence_generator,
        on_start: Optional[Callable[[], None]] = None,
        on_finish: Optional[Callable[[], None]] = None
    ):
        """
        Reproduce oraciones generadas en streaming (frase a frase).
        Sintetiza la siguiente oración en segundo plano mientras reproduce la actual
        para una experiencia instantánea y sin silencios.
        """
        thread = threading.Thread(
            target=self._speak_stream_worker,
            args=(sentence_generator, on_start, on_finish),
            daemon=True
        )
        thread.start()

    def _speak_stream_worker(
        self,
        sentence_generator,
        on_start: Optional[Callable[[], None]],
        on_finish: Optional[Callable[[], None]]
    ):
        import queue
        with self._lock:
            self._stop_requested = False
            self.is_speaking = True
            audio_queue = queue.Queue(maxsize=4)
            started_callback_fired = False

            # Hilo productor: sintetiza oraciones a archivos temporales
            def _producer():
                try:
                    for sentence in sentence_generator:
                        if self._stop_requested:
                            break
                        clean = self.clean_text_for_speech(sentence)
                        if not clean or len(clean.strip()) < 2:
                            continue

                        if self.on_speech_started:
                            try:
                                self.on_speech_started(clean)
                            except Exception:
                                pass

                        if self.offline_only:
                            audio_queue.put(("sapi", clean))
                            continue

                        temp_audio = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
                        temp_path = temp_audio.name
                        temp_audio.close()

                        try:
                            asyncio.run(self._generate_audio_file(clean, temp_path))
                            audio_queue.put(("file", temp_path))
                        except Exception as ex:
                            logger.warning(f"Edge-TTS stream falló ({ex}); usando fallback SAPI5 offline.")
                            if os.path.exists(temp_path):
                                try:
                                    os.remove(temp_path)
                                except Exception:
                                    pass
                            audio_queue.put(("sapi", clean))
                finally:
                    audio_queue.put(None)  # Centinela de fin

            prod_thread = threading.Thread(target=_producer, daemon=True)
            prod_thread.start()

            # Consumidor: reproduce en orden conforme van estando listos
            try:
                while not self._stop_requested:
                    item = audio_queue.get()
                    if item is None:
                        break  # Fin del stream

                    kind, payload_val = item if isinstance(item, tuple) else ("file", item)

                    if self._stop_requested:
                        if kind == "file" and os.path.exists(payload_val):
                            try:
                                os.remove(payload_val)
                            except Exception:
                                pass
                        break

                    if not started_callback_fired and on_start:
                        try:
                            on_start()
                            started_callback_fired = True
                        except Exception as e:
                            logger.error(f"Error en callback on_start: {e}")

                    if kind == "sapi":
                        self._speak_sapi5(payload_val)
                        continue

                    try:
                        pygame.mixer.music.load(payload_val)
                        pygame.mixer.music.play()

                        while pygame.mixer.music.get_busy() and not self._stop_requested:
                            pygame.time.Clock().tick(25)

                        if self._stop_requested:
                            pygame.mixer.music.stop()
                    except Exception as play_err:
                        logger.error(f"Error reproduciendo chunk de audio en stream: {play_err}")
                    finally:
                        try:
                            pygame.mixer.music.unload()
                        except Exception:
                            pass
                        if os.path.exists(payload_val):
                            try:
                                os.remove(payload_val)
                            except Exception:
                                pass

            finally:
                self.is_speaking = False
                # Limpiar cualquier archivo residual en la cola
                while not audio_queue.empty():
                    try:
                        residual = audio_queue.get_nowait()
                        if residual:
                            r_kind, r_val = residual if isinstance(residual, tuple) else ("file", residual)
                            if r_kind == "file" and r_val and os.path.exists(r_val):
                                os.remove(r_val)
                    except Exception:
                        pass

                if on_finish:
                    try:
                        on_finish()
                    except Exception as e:
                        logger.error(f"Error en callback on_finish: {e}")

                if self.on_speech_finished:
                    try:
                        self.on_speech_finished()
                    except Exception:
                        pass

    def stop(self):
        """Detiene la reproducción de voz actual inmediatamente."""
        self._stop_requested = True
        try:
            if pygame.mixer.get_init():
                pygame.mixer.music.stop()
        except Exception:
            pass
        self.is_speaking = False

    def export_debate_podcast(
        self,
        turns: list,
        output_path: str,
        topic: str = "",
        role_voices: Optional[dict] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None
    ) -> bool:
        """
        Exporta el debate completo de la Mesa Redonda como un podcast MP3 continuo.
        Sintetiza la voz secuencial de cada rol participante (Álvaro, Jorge, Elvira, Dalia)
        y ensambla los cuadros de audio MPEG en un archivo único de alta fidelidad.
        """
        if not turns:
            logger.warning("No hay turnos para exportar en el podcast.")
            return False

        default_voices = {
            "estratega": "es-ES-AlvaroNeural",
            "critico": "es-ES-ElviraNeural",
            "director": "es-MX-JorgeNeural",
            "sendero_a": "es-ES-AlvaroNeural",
            "sendero_b": "es-MX-DaliaNeural",
            "cisne_negro": "es-ES-ElviraNeural",
            "fisiologo": "es-ES-AlvaroNeural",
            "traumatologo": "es-ES-ElviraNeural",
            "arquitecto": "es-ES-AlvaroNeural",
            "seguridad_qa": "es-ES-ElviraNeural",
            "estoico": "es-MX-JorgeNeural",
            "pragmatico": "es-ES-AlvaroNeural",
            "defensor": "es-ES-AlvaroNeural",
            "fiscal": "es-ES-ElviraNeural",
            "juez": "es-MX-JorgeNeural"
        }
        active_role_voices = role_voices or {}

        # Lista de segmentos: (texto, voz, etiqueta)
        segments = []
        if topic and topic.strip():
            intro_text = f"Bienvenidos a la sesión de la Mesa Redonda F3NIX. Tema en deliberación: {topic.strip()}."
            segments.append((intro_text, "es-MX-JorgeNeural", "Presentación F3NIX"))

        for turn in turns:
            role_id = turn.get("role", "estratega")
            phase = turn.get("phase", "")
            title = turn.get("title", "")
            content = turn.get("content", "").strip()
            if not content:
                continue

            voice = active_role_voices.get(role_id) or default_voices.get(role_id, "es-MX-JorgeNeural")
            heading = phase or title or f"Turno de {role_id.capitalize()}"
            clean = self.clean_text_for_speech(content)
            speech_text = f"{heading}. {clean}"
            segments.append((speech_text, voice, heading))

        total_segments = len(segments)
        if total_segments == 0:
            return False

        temp_files = []
        try:
            for idx, (text_chunk, voice, label) in enumerate(segments):
                if is_cancelled and is_cancelled():
                    logger.info("Exportación de podcast cancelada por el usuario.")
                    return False

                if on_progress:
                    try:
                        on_progress(idx, total_segments, f"Sintetizando: {label} ({idx+1}/{total_segments})")
                    except Exception:
                        pass

                temp_f = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3")
                temp_p = temp_f.name
                temp_f.close()
                temp_files.append(temp_p)

                asyncio.run(self._generate_audio_file(text_chunk, temp_p, voice=voice))

            # Concatenación binaria directa de tramas MP3
            if on_progress:
                try:
                    on_progress(total_segments, total_segments, "Ensamblando Podcast MP3 definitivo...")
                except Exception:
                    pass

            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            with open(output_path, "wb") as outfile:
                for temp_p in temp_files:
                    if os.path.exists(temp_p):
                        with open(temp_p, "rb") as infile:
                            outfile.write(infile.read())

            logger.info(f"Podcast de Mesa Redonda exportado exitosamente a: {output_path}")
            return True

        except Exception as e:
            logger.error(f"Error exportando podcast de debate: {e}")
            return False
        finally:
            for temp_p in temp_files:
                if os.path.exists(temp_p):
                    try:
                        os.remove(temp_p)
                    except Exception:
                        pass

