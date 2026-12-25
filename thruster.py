import os
import sys
import json
import logging
import threading
from typing import Optional, List, Dict, Any
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu
from PyQt6.QtGui import QIcon
from PyQt6.QtCore import QCoreApplication

from core.ai_engine import AIEngine
from core.voice_speaker import VoiceSpeaker
from core.voice_listener import VoiceListener
from core.multi_agent_council import MultiAgentCouncil
from core.task_manager import TaskManager
from core.system_audio_listener import SystemAudioListener
import keyboard
from ui.floating_avatar import FloatingAvatar
from ui.f3nix_studio import F3nixStudio
from ui.selection_copilot import SelectionCopilotWidget
from ui.model_downloader_dialog import ModelDownloaderDialog
from ui.command_deck import CommandDeckDialog
from ui.quick_guide_dialog import QuickGuideDialog
from ui.environment_doctor_dialog import EnvironmentDoctorDialog
from ui.quick_launcher_bar import QuickLauncherBar
from ui.call_dialog import F3nixCallDialog
from ui.snip_overlay import ScreenSnipOverlay
from core.environment_doctor import EnvironmentDoctor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("ThrusterMain")

def load_config(config_path="config.json"):
    defaults = {
        "ollama_url": "http://localhost:11434",
        "model": "thruster_ai",
        "fallback_model": "llama3.1",
        "ptt_key": "f12",
        "voice_tts": "es-MX-JorgeNeural",
        "stt_language": "es-ES",
        "avatar_image": "thruster_avatar.jpg",
        "show_subtitles": True
    }
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
        except Exception as e:
            logger.error(f"No se pudo cargar {config_path}: {e}")
    return defaults

def save_config(config, config_path="config.json"):
    try:
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        logger.info(f"Configuración guardada en {config_path}")
    except Exception as e:
        logger.error(f"No se pudo guardar {config_path}: {e}")

class ThrusterApp:
    def __init__(self, config):
        self.config = config

        # 0. Diagnóstico y Auto-Reparación de Entorno (Doctor F3NIX)
        self._ensure_environment_health()

        # Cargar clave de Groq desde f3nix_secrets.json, entorno o config.json
        groq_api_key = config.get("groq_api_key") or os.environ.get("GROQ_API_KEY")
        if not groq_api_key and os.path.exists("f3nix_secrets.json"):
            try:
                with open("f3nix_secrets.json", "r", encoding="utf-8") as sf:
                    secrets_data = json.load(sf)
                    groq_api_key = secrets_data.get("groq_api_key")
            except Exception:
                pass

        groq_model = config.get("groq_model", "qwen/qwen3.8-27b")
        local_only_mode = bool(config.get("local_only_mode", False))
        self_critique_enabled = bool(config.get("self_critique_enabled", True))

        # 1. Inicializar Motores de IA y Memoria (Motor Híbrido 3-Velocidades Groq + fallback Ollama)
        self.ai = AIEngine(
            base_url=config.get("ollama_url", "http://localhost:11434"),
            default_model=config.get("model", "thruster_ai"),
            groq_api_key=groq_api_key if config.get("groq_enabled", True) else None,
            groq_model=groq_model,
            local_only_mode=local_only_mode,
            self_critique_enabled=self_critique_enabled
        )
        self.memory = self.ai.memory

        # Voz preferida persistente: lee de la Bóveda de Memoria o de config.json (Default: Mexicano)
        saved_voice = getattr(self.ai, "memory", None) and self.ai.memory.data.get("preferred_voice")
        if not saved_voice:
            saved_voice = config.get("voice_tts", "es-MX-JorgeNeural")
        self.config["voice_tts"] = saved_voice

        self.speaker = VoiceSpeaker(
            voice=saved_voice,
            rate=config.get("voice_rate", "+18%"),
            offline_only=local_only_mode
        )

        # 2. Inicializar Interfaz HUD
        self.hud = FloatingAvatar(avatar_path=config.get("avatar_image", "thruster_avatar.jpg"))
        self.hud.show_subtitles = config.get("show_subtitles", True)
        self.hud.current_voice = saved_voice
        self._cancel_requested = False

        # Restaurar posición guardada del avatar en pantalla
        self.hud.restore_position(config.get("avatar_x"), config.get("avatar_y"))

        # Sincronizar modelos disponibles con el HUD
        installed_models = self.ai.list_installed_models()
        self.hud.available_models = installed_models
        self.hud.active_model = self.ai.current_model

        # 3. Inicializar Mesa Redonda Multi-IA y Workspace F3NIX Studio
        self.council = MultiAgentCouncil(
            base_url=config.get("ollama_url", "http://localhost:11434"),
            vault=self.memory,
            local_only_mode=local_only_mode
        )
        self.studio = F3nixStudio(memory_vault=self.memory, rag=self.ai.rag, council=self.council, speaker=self.speaker)
        self.studio.set_local_only_ui_state(local_only_mode, emit_signal=False)
        self.hud.local_only_mode = local_only_mode
        self.studio.sync_models_and_voices(
            installed_models,
            self.ai.current_model,
            self.speaker.current_voice
        )

        # 4. Inicializar Escuchador de Teclado Push-to-Talk (F12) con señales Qt y Groq Whisper
        self.listener = VoiceListener(
            ptt_key=config.get("ptt_key", "f12"),
            language=config.get("stt_language", "es-ES"),
            groq_api_key=groq_api_key if (config.get("groq_whisper", True) and not local_only_mode) else None,
            parent=self.hud
        )
        self._groq_api_key = groq_api_key
        self.listener.start_listening_signal.connect(self.on_start_listening)
        self.listener.stop_listening_signal.connect(self.on_stop_listening)
        self.listener.transcription_ready.connect(self.on_transcription_ready)
        self.listener.dictation_ready.connect(self.on_dictation_ready)
        self.listener.dictation_state_changed.connect(self.on_dictation_state_changed)
        self.listener.error_occurred.connect(self.on_listener_error)

        # Configurar interrupción y detección de voz para manos libres
        self.listener.barge_in_callback = self.speaker.stop
        self.listener.is_speaking_checker = lambda: getattr(self.speaker, "is_speaking", False)

        # Filtro Anti-Eco Acústico de ChoferPro: notificar al listener qué habla el asistente
        self.speaker.on_speech_started = lambda text: self.listener.set_last_assistant_speech(text)
        self.speaker.on_speech_finished = lambda: self.listener.mark_speech_ended()

        self.call_dialog: Optional[F3nixCallDialog] = None

        # Restaurar skin del avatar, modo manos libres y modo charla amigo
        saved_skin = config.get("skin", "cyberpunk")
        self.hud.apply_skin(saved_skin)
        if config.get("hands_free", False):
            self.hud.hands_free_active = True
            self.listener.set_hands_free(True)
        if config.get("friend_mode", False):
            self.hud.is_friend_mode = True
            if hasattr(self.hud, "friend_chat_btn"):
                self.hud.friend_chat_btn.setStyleSheet(
                    "QPushButton { background: #FFB703; color: #000000; border: 1px solid #FFA000; border-radius: 9px; font-size: 10px; font-weight: bold; padding: 0; }"
                    "QPushButton:hover { background: #FFC107; color: #000000; }"
                )
            self.ai.set_friend_mode(True)

        # Conectar señales del HUD
        self.hud.clear_history_requested.connect(self.ai.clear_history)
        self.hud.quit_requested.connect(self.shutdown)
        self.hud.text_submitted.connect(self.on_transcription_ready)
        self.hud.model_change_requested.connect(self.on_model_changed)
        self.hud.analyze_clipboard_requested.connect(self.analyze_clipboard_now)
        self.hud.open_model_store_requested.connect(self.open_model_store)
        self.hud.open_command_deck_requested.connect(self.open_command_deck)
        self.hud.open_quick_guide_requested.connect(self.open_quick_guide)
        self.hud.voice_change_requested.connect(self.on_voice_changed)
        self.hud.file_dropped.connect(self.on_file_dropped)
        self.hud.toggle_studio_requested.connect(self.toggle_studio)
        self.hud.open_doctor_requested.connect(self.open_environment_doctor)
        self.hud.position_changed.connect(self.on_avatar_position_changed)
        self.hud.skin_changed.connect(self.on_skin_changed)
        self.hud.avatar_image_changed.connect(self.on_avatar_image_changed)
        self.hud.hands_free_toggled.connect(self.on_hands_free_toggled)
        self.hud.friend_mode_toggled.connect(self.on_friend_mode_toggled)
        self.hud.open_call_dialog_requested.connect(self.open_call_dialog)
        self.hud.local_only_toggled.connect(self.on_local_only_mode_changed)
        self.hud.interrupt_requested.connect(self.interrupt_ai)

        # Conectar señales del Studio
        self.studio.chat_submitted.connect(self.on_transcription_ready)
        self.studio.model_changed.connect(self.on_model_changed)
        self.studio.voice_changed.connect(self.on_voice_changed)
        self.studio.file_loaded.connect(self.on_studio_file_loaded)
        self.studio.folder_indexed.connect(self.on_project_folder_indexed)
        self.studio.debate_concluded.connect(self.on_debate_concluded)
        self.studio.open_model_store_requested.connect(self.open_model_store)
        self.studio.open_doctor_requested.connect(self.open_environment_doctor)
        self.studio.local_only_mode_changed.connect(self.on_local_only_mode_changed)
        self.studio.window_closed.connect(self.on_studio_closed)

        # Conectar callbacks de IA (temporizadores y telemetría de actividad)
        self.ai.on_timer_finished_callback = self.on_timer_finished
        self.ai.on_activity_callback = self.studio.log_activity

        # 5. Inicializar Barra de Invocación Rápida Global (Alt + F)
        self.launcher = QuickLauncherBar(ai_engine=self.ai, speaker=self.speaker)
        self.launcher.open_studio_requested.connect(self.toggle_studio)
        self.hud.toggle_quick_launcher_requested.connect(self.launcher.toggle_launcher)
        self.hud.toggle_turbo_requested.connect(self.on_toggle_turbo)
        self.studio.turbo_mode_changed.connect(self.on_turbo_mode_changed)
        self._is_ai_busy = False

        # 6. Inicializar Gestor de Tareas To-Do y sincronizar con el HUD
        self.task_manager = TaskManager()
        self.ai.task_manager = self.task_manager
        self.hud.update_tasks(self.task_manager.get_all_tasks())
        self.hud.task_added.connect(self.on_task_added)
        self.hud.task_toggled.connect(self.on_task_toggled)
        self.hud.task_deleted.connect(self.on_task_deleted)
        self.hud.clear_completed_tasks_requested.connect(self.on_clear_completed_tasks)
        self.hud.trigger_screen_analysis_requested.connect(self.on_trigger_screen_analysis)
        self.hud.trigger_system_audio_summary_requested.connect(self.on_trigger_audio_summary)
        self.hud.trigger_selection_copilot_requested.connect(self.on_trigger_selection_copilot)
        self.hud.trigger_smart_dictation_requested.connect(self.on_trigger_smart_dictation)
        self.hud.trigger_snip_overlay_requested.connect(self.on_trigger_snip_overlay)

        # 7. Inicializar Copiloto Flotante, Recorte IA (OCR) y Resumen de Reuniones/Videos
        self.copilot = SelectionCopilotWidget(ai_engine=self.ai)
        self.audio_listener = SystemAudioListener(
            ai_engine=self.ai,
            groq_api_key=groq_api_key if not local_only_mode else None,
            task_manager=self.task_manager
        )
        self.snip_overlay = ScreenSnipOverlay()
        self.snip_overlay.snip_completed.connect(self.on_snip_completed)
        self.snip_overlay.snip_cancelled.connect(self.on_snip_cancelled)
        self._prev_hands_free_before_call = None

        # Registrar atajos globales de teclado en Windows
        try:
            keyboard.add_hotkey("alt+f", lambda: self.hud.toggle_quick_launcher_requested.emit())
            keyboard.add_hotkey("ctrl+alt+s", lambda: self.hud.trigger_screen_analysis_requested.emit())
            keyboard.add_hotkey("ctrl+alt+c", lambda: self.hud.trigger_selection_copilot_requested.emit())
            keyboard.add_hotkey("ctrl+alt+d", lambda: self.hud.trigger_smart_dictation_requested.emit())
            keyboard.add_hotkey("ctrl+alt+r", lambda: self.hud.trigger_snip_overlay_requested.emit())
            keyboard.add_hotkey("ctrl+alt+l", lambda: self.hud.open_call_dialog_requested.emit())
            keyboard.add_hotkey("esc", self.on_global_esc_pressed)
            logger.info("Atajos globales Alt+F, Ctrl+Alt+S/C/D/R/L y Esc (Kill-Switch) registrados.")
        except Exception as e:
            logger.warning(f"No se pudieron registrar algunos atajos globales: {e}")

        # 8. Inicializar Bandeja del Sistema (System Tray) e Historial de Portapapeles (Clipboard Ring)
        self._setup_system_tray()
        try:
            QApplication.clipboard().dataChanged.connect(self.on_clipboard_data_changed)
        except Exception as e:
            logger.warning(f"No se pudo conectar el monitor de portapapeles: {e}")

    def _setup_system_tray(self):
        """Configura el icono interactivo en el área de notificaciones de Windows."""
        try:
            if not QSystemTrayIcon.isSystemTrayAvailable():
                return
            avatar_raw = self.config.get("avatar_image", "thruster_avatar.jpg")
            avatar_path = self.hud._resolve_image_path(avatar_raw) if hasattr(self.hud, "_resolve_image_path") else avatar_raw
            if avatar_path and os.path.exists(avatar_path):
                tray_icon = QIcon(avatar_path)
            else:
                tray_icon = self.hud.windowIcon()

            self.tray = QSystemTrayIcon(tray_icon, parent=self.hud)
            self.tray.setToolTip("Proyecto F3NIX - Asistente de Escritorio IA")

            tray_menu = QMenu()
            tray_menu.setStyleSheet(
                "QMenu { background-color: #1A1E29; color: #FFFFFF; border: 1px solid #2E384D; padding: 4px; border-radius: 6px; }"
                "QMenu::item { padding: 6px 20px; border-radius: 4px; }"
                "QMenu::item:selected { background-color: #00E5FF; color: #000000; font-weight: bold; }"
            )

            title_act = tray_menu.addAction("⚡ F3NIX Asistente de Escritorio")
            title_act.setEnabled(False)
            tray_menu.addSeparator()

            toggle_hud_act = tray_menu.addAction("👁️ Mostrar / Ocultar HUD")
            toggle_hud_act.triggered.connect(self.toggle_hud_visibility)

            mini_mode_act = tray_menu.addAction("🔮 Modo Mini-Orbe Zen")
            mini_mode_act.triggered.connect(self.hud.toggle_mini_mode)

            turbo_act = tray_menu.addAction("⚡ Alternar Modo Turbo")
            turbo_act.triggered.connect(self.on_toggle_turbo)

            studio_act = tray_menu.addAction("⛶ F3NIX Studio")
            studio_act.triggered.connect(self.toggle_studio)

            tray_menu.addSeparator()
            quit_act = tray_menu.addAction("Cerrar F3NIX")
            quit_act.triggered.connect(self.shutdown)

            self.tray.setContextMenu(tray_menu)
            self.tray.activated.connect(self.on_tray_activated)
            self.tray.show()
            logger.info("Icono de bandeja del sistema (System Tray) iniciado con éxito.")
        except Exception as e:
            logger.warning(f"No se pudo inicializar la bandeja del sistema: {e}")

    def on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if self.studio.isVisible():
                self.studio.raise_()
                self.studio.activateWindow()
            else:
                self.toggle_hud_visibility()
        elif reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.toggle_studio()

    def toggle_hud_visibility(self):
        if self.hud.isVisible():
            self.hud.hide()
        else:
            if self.studio.isVisible():
                self.studio.hide()
            self.hud.show()
            self.hud.raise_()
            self.hud.activateWindow()

    def on_clipboard_data_changed(self):
        """Vigila pasivamente el portapapeles y guarda las copias en ClipboardRing."""
        try:
            from core.f3nix_tools import F3nixTools
            text = QApplication.clipboard().text()
            if text and len(text.strip()) > 1:
                F3nixTools.clipboard_ring.add(text)
        except Exception:
            pass

    def on_avatar_position_changed(self, x: int, y: int):
        """Persiste la posición del avatar en pantalla para futuros arranques."""
        self.config["avatar_x"] = x
        self.config["avatar_y"] = y
        save_config(self.config)

    def on_skin_changed(self, skin_key: str):
        """Persiste el skin visual seleccionado para el HUD."""
        self.config["skin"] = skin_key
        save_config(self.config)
        if hasattr(self, "studio") and self.studio:
            self.studio.log_activity("Personalización", "Skin de Avatar Cambiado", skin_key)

    def on_avatar_image_changed(self, img_path: str):
        """Persiste la nueva imagen personalizada del avatar."""
        self.config["avatar_image"] = img_path
        save_config(self.config)
        if hasattr(self, "studio") and self.studio:
            self.studio.log_activity("Personalización", "Imagen de Avatar Actualizada", os.path.basename(img_path))

    def on_hands_free_toggled(self, enabled: bool):
        """Persiste el estado de manos libres y actualiza el escuchador."""
        self.listener.set_hands_free(enabled)
        self.config["hands_free"] = enabled
        save_config(self.config)
        if hasattr(self, "studio") and self.studio:
            self.studio.log_activity("Sistema", "Modo Manos Libres", "Activado" if enabled else "Desactivado")

    def _emit_call_state(self, state: str):
        """Actualiza de forma segura desde cualquier hilo el estado visual del diálogo de llamada."""
        if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
            self.call_dialog.call_state_changed.emit(state)

    def open_call_dialog(self):
        """Abre o cuelga la interfaz de llamada telefónica interactiva en tiempo real (Ctrl + Alt + L)."""
        if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
            self.call_dialog.end_call()
            return

        current_tone = getattr(self.ai, "call_tone", "amigo")
        self._prev_hands_free_before_call = bool(getattr(self.listener, "hands_free", False))
        self.call_dialog = F3nixCallDialog(
            parent=None,
            current_tone=current_tone,
            hands_free=True
        )

        # Ubicar la ventana en un lugar cómodo relativo al avatar
        avatar_pos = self.hud.pos()
        target_x = max(20, avatar_pos.x() - 410)
        target_y = max(20, avatar_pos.y() - 100)
        self.call_dialog.move(target_x, target_y)

        # Sincronizar imagen de avatar si existe
        if getattr(self.hud, "avatar_pixmap", None):
            self.call_dialog.set_avatar_image(self.hud.avatar_pixmap)

        # Activar modo amigo / voz en el motor de IA
        self.ai.set_friend_mode(True)
        self.hud.is_friend_mode = True
        if hasattr(self.hud, "friend_chat_btn"):
            self.hud.friend_chat_btn.setStyleSheet(
                "QPushButton { background: #FFB703; color: #000000; border: 1px solid #FFA000; border-radius: 9px; font-size: 10px; font-weight: bold; padding: 0; }"
            )

        # Asegurar manos libres para flujo telefónico natural (se restaurará el estado previo al colgar)
        if not self.listener.hands_free:
            self.listener.set_hands_free(True)
            self.hud.hands_free_active = True

        # Conectar señales de la llamada
        self.call_dialog.call_ended.connect(self.on_call_ended)
        self.call_dialog.query_submitted.connect(self.on_transcription_ready)
        self.call_dialog.hands_free_toggled.connect(self.on_hands_free_toggled)
        self.call_dialog.tone_changed.connect(self.on_call_tone_changed)
        self.call_dialog.mute_toggled.connect(self.on_call_mute_toggled)
        self.call_dialog.barge_in_requested.connect(self.interrupt_ai)
        self.call_dialog.manual_mic_toggled.connect(self.on_call_mic_button_clicked)

        self.call_dialog.show()

        user_name = self._get_user_name()
        salutation = self._get_salutation()
        if current_tone == "sin_filtro":
            greeting = f"¿Qué hacés, {user_name}? Me tenés al teléfono. Decime qué quilombo tenés hoy y lo resolvemos sin filtro."
        elif current_tone == "director":
            greeting = f"Línea directa activa, {salutation}. Cuénteme la situación y definamos el siguiente paso estratégico."
        else:
            greeting = f"¡Qué hacés, {user_name}! Acá estoy en llamada. ¿Qué onda tu día? Contame y lo charlamos relajados."

        self.call_dialog.assistant_speech_received.emit(greeting, True)
        self.hud.subtitle_received.emit("Llamada F3NIX 📞", greeting)
        self.speaker.speak(
            greeting,
            on_start=lambda: (self.hud.state_changed.emit("speaking"), self._emit_call_state("speaking")),
            on_finish=lambda: (self.hud.state_changed.emit("idle"), self._emit_call_state("listening"))
        )
        if hasattr(self, "studio") and self.studio:
            self.studio.log_activity("Llamada", f"Llamada Iniciada ({current_tone.upper()})", "Voz a voz interactivo con filtro anti-eco")

    def on_call_mic_button_clicked(self):
        """Botón verde 🎙️ de llamada: interrumpe si F3NIX habla, o inicia/detiene grabación manual PTT."""
        if self._is_ai_busy or self.speaker.is_speaking:
            self.interrupt_ai()
            self._emit_call_state("listening")
            return

        is_rec = self.listener.toggle_manual_recording(dictation_mode=False)
        if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
            self.call_dialog.set_manual_recording_visual(is_rec)
        try:
            from core.f3nix_tools import F3nixTools
            F3nixTools.play_sound_chime("start" if is_rec else "stop")
        except Exception:
            pass

    def on_call_ended(self):
        """Finaliza la llamada telefónica, restaura manos libres y genera Acta Automática en segundo plano."""
        self.speaker.stop()
        # Cancelar grabación manual si el usuario colgó grabando
        if getattr(self.listener, "_manual_recording_active", False):
            self.listener._manual_recording_active = False
            self.listener._dictation_mode_active = False
            self.listener.is_recording = False

        # Restaurar estado previo de Manos Libres
        prev_hf = getattr(self, "_prev_hands_free_before_call", None)
        if prev_hf is not None:
            self.listener.set_hands_free(prev_hf)
            self.hud.hands_free_active = prev_hf
            self._prev_hands_free_before_call = None

        self.ai.set_friend_mode(False)
        self.hud.is_friend_mode = False
        if hasattr(self.hud, "friend_chat_btn"):
            self.hud.friend_chat_btn.setStyleSheet(
                "QPushButton { background: rgba(255, 183, 3, 0.15); color: #FFB703; border: 1px solid rgba(255, 183, 3, 0.4); border-radius: 9px; font-size: 10px; padding: 0; }"
                "QPushButton:hover { background: #FFB703; color: #000000; font-weight: bold; }"
            )
        self.hud.state_changed.emit("idle")

        # Capturar historial de la llamada para Acta Automática (si hubo >= 2 turnos del usuario)
        call_turns = []
        if hasattr(self, "call_dialog") and self.call_dialog:
            call_turns = list(getattr(self.call_dialog, "call_history", []))
            self.call_dialog.call_history = []

        user_turns_count = sum(1 for t in call_turns if t.get("role") == "user" and t.get("text", "").strip())
        if user_turns_count >= 2:
            self.hud.subtitle_received.emit("📞 Acta Automática", "Llamada finalizada. Guardando conclusiones y tareas...")

            def _save_minutes_worker():
                try:
                    res = self.ai.summarize_call_session(call_turns)
                    if res.get("saved"):
                        n_tasks = len(res.get("tasks_added", []))
                        self.hud.tasks_updated.emit(self.task_manager.get_all_tasks())
                        summary_msg = res.get("summary", "")
                        suffix = f" (+{n_tasks} tareas)" if n_tasks else ""
                        self.hud.subtitle_received.emit("📞 Acta Guardada", f"{summary_msg}{suffix}")
                        if hasattr(self, "studio") and self.studio:
                            self.studio.append_chat_message("F3nix [Acta de Llamada]", f"{summary_msg}{suffix}")
                except Exception as ex:
                    logger.error(f"Error generando Acta de Llamada: {ex}")

            threading.Thread(target=_save_minutes_worker, daemon=True).start()
        else:
            self.hud.subtitle_received.emit("Llamada", "Llamada finalizada. F3NIX en modo asistente estándar.")

        if hasattr(self, "studio") and self.studio:
            self.studio.log_activity("Llamada", "Llamada Finalizada", "Conexión telefónica cerrada")

    def on_call_tone_changed(self, new_tone: str):
        """Ajusta el tono de personalidad en caliente durante la llamada."""
        self.ai.set_call_tone(new_tone)
        user_name = self._get_user_name()
        if new_tone == "sin_filtro":
            phrase = f"Modo sin filtro activado, {user_name}. Preparate que no me guardo nada."
        elif new_tone == "director":
            phrase = f"Modo director estratégico fijado. Visión macro y ejecución implacable."
        else:
            phrase = f"Modo colega amigo activado. Todo relax, confianza y humor."
        if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
            self.call_dialog.assistant_speech_received.emit(phrase, True)
        self.hud.subtitle_received.emit("Tono Llamada", phrase)
        self.speaker.speak(
            phrase,
            on_start=lambda: (self.hud.state_changed.emit("speaking"), self._emit_call_state("speaking")),
            on_finish=lambda: (self.hud.state_changed.emit("idle"), self._emit_call_state("listening"))
        )

    def on_call_mute_toggled(self, is_muted: bool):
        """Maneja el silenciamiento de voz."""
        if is_muted:
            self.speaker.stop()

    def on_friend_mode_toggled(self, enabled: bool):
        """Activa o desactiva el Modo Charla con un Amigo y coordina el flujo de llamada telefónica."""
        if enabled:
            self.open_call_dialog()
        else:
            if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
                self.call_dialog.end_call()
            else:
                self.on_call_ended()

    def on_global_esc_pressed(self):
        """Atajo global Esc: interrumpe a F3NIX si está hablando o procesando."""
        if self._is_ai_busy or self.speaker.is_speaking or self.hud.current_state in ["speaking", "thinking", "alarm"]:
            self.interrupt_ai()

    def interrupt_ai(self):
        """Kill-Switch: corta inmediatamente la voz, cancela la inferencia en curso y devuelve el HUD a idle."""
        if not self._is_ai_busy and not self.speaker.is_speaking and self.hud.current_state not in ["speaking", "thinking"]:
            return
        logger.info("Kill-Switch: Interrupción solicitada por el usuario.")
        self._cancel_requested = True
        self.speaker.stop()
        self._is_ai_busy = False
        self.hud.state_changed.emit("idle")
        self.hud.subtitle_received.emit("F3nix", "⏹️ Respuesta cancelada.")
        try:
            from core.f3nix_tools import F3nixTools
            F3nixTools.play_sound_chime("cancel")
        except Exception:
            pass

    def on_task_added(self, text: str):
        """Agrega una tarea desde el HUD o por voz y actualiza la vista."""
        self.task_manager.add_task(text)
        self.hud.update_tasks(self.task_manager.get_all_tasks())

    def on_task_toggled(self, task_id: str):
        """Alterna el estado completado de una tarea."""
        self.task_manager.toggle_task(task_id)
        self.hud.update_tasks(self.task_manager.get_all_tasks())

    def on_task_deleted(self, task_id: str):
        """Elimina una tarea."""
        self.task_manager.delete_task(task_id)
        self.hud.update_tasks(self.task_manager.get_all_tasks())

    def on_clear_completed_tasks(self):
        """Limpia las tareas completadas."""
        self.task_manager.clear_completed()
        self.hud.update_tasks(self.task_manager.get_all_tasks())

    def on_trigger_screen_analysis(self):
        """Dispara captura y análisis multimodal con Moondream ('Mira esto')."""
        if self._is_ai_busy:
            return
        self._is_ai_busy = True
        self.hud.state_changed.emit("thinking")
        self.hud.brain_badge_changed.emit("Visión 👁️")
        self.hud.subtitle_received.emit("F3nix", "👁️ Capturando y analizando tu pantalla con Moondream...")
        threading.Thread(
            target=self._process_screen_analysis_turn,
            daemon=True
        ).start()

    def _process_screen_analysis_turn(self):
        try:
            from core.f3nix_tools import F3nixTools
            screen_data = F3nixTools.capture_screen()
            if not screen_data.get("success"):
                self.hud.subtitle_received.emit("F3nix", f"Error capturando pantalla: {screen_data.get('error')}")
                self.hud.state_changed.emit("idle")
                return

            base64_img = screen_data.get("base64")
            prompt = "Analiza lo que ves en mi pantalla. Explica qué ventana o contenido principal está visible y destaca cualquier error, código o información relevante."
            self._process_streaming_turn(prompt, image_base64=base64_img)
        except Exception as e:
            logger.error(f"Error en análisis de pantalla: {e}")
            self.hud.subtitle_received.emit("F3nix", f"Error: {e}")
            self.hud.state_changed.emit("idle")
        finally:
            self._is_ai_busy = False

    def on_trigger_selection_copilot(self):
        """Captura la selección activa en Windows y despliega el mini copiloto flotante (Ctrl+Alt+C)."""
        import time
        try:
            # Simular Ctrl+C para capturar la selección del usuario
            keyboard.send("ctrl+c")
            time.sleep(0.08)
            clip_text = QApplication.clipboard().text().strip()
            if clip_text:
                self.copilot.show_at_cursor(clip_text)
            else:
                self.hud.subtitle_received.emit("F3NIX Copiloto", "Selecciona primero un texto y presiona Ctrl+Alt+C.")
        except Exception as e:
            logger.error(f"Error activando Copiloto de Selección: {e}")

    def on_trigger_smart_dictation(self):
        """Dictado Inteligente Global estilo Wispr Flow (Ctrl + Alt + D): inicia o detiene y pega texto limpio."""
        self.speaker.stop()
        is_rec = self.listener.toggle_manual_recording(dictation_mode=True)
        try:
            from core.f3nix_tools import F3nixTools
            F3nixTools.play_sound_chime("start" if is_rec else "stop")
        except Exception:
            pass

    def on_dictation_state_changed(self, is_recording: bool):
        """Actualiza el HUD al iniciar o detener el Dictado Inteligente Global."""
        if is_recording:
            self.hud.state_changed.emit("listening")
            self.hud.subtitle_received.emit("✍️ Dictado (Ctrl+Alt+D)", "Escuchando... Presiona Ctrl+Alt+D al terminar para pegar.")
        else:
            self.hud.state_changed.emit("thinking")
            self.hud.subtitle_received.emit("✍️ Dictado", "⚡ Limpiando muletillas y pegando en tu cursor...")

    def on_dictation_ready(self, raw_text: str):
        """Pule el texto dictado con Groq/Ollama y lo pega al instante en la app activa restaurando el portapapeles."""
        def _dictation_worker():
            try:
                polished = self.ai.polish_dictated_text(raw_text)
                if polished:
                    from core.f3nix_tools import F3nixTools
                    F3nixTools.paste_into_active_window(polished)
                    self.hud.subtitle_received.emit("✍️ Pegado", polished)
                    if hasattr(self, "studio") and self.studio:
                        self.studio.append_chat_message("F3nix [Dictado]", polished)
            except Exception as ex:
                logger.error(f"Error en Dictado Inteligente: {ex}")
                self.hud.subtitle_received.emit("✍️ Error", str(ex))
            finally:
                self.hud.state_changed.emit("idle")

        threading.Thread(target=_dictation_worker, daemon=True).start()

    def on_trigger_snip_overlay(self):
        """Despliega el selector visual de recorte de pantalla + IA (Ctrl + Alt + R)."""
        if self._is_ai_busy:
            self.hud.subtitle_received.emit("F3nix", "Espera a que termine la consulta actual para recortar.")
            return
        self.snip_overlay.start_snip()

    def on_snip_cancelled(self):
        self.hud.state_changed.emit("idle")

    def on_snip_completed(self, ocr_text: str, image_base64: str):
        """Procesa un recorte de pantalla: OCR ultrarrápido (<1s con Groq) o fallback a Visión si no hay texto."""
        if self._is_ai_busy:
            return
        self._is_ai_busy = True
        self.hud.state_changed.emit("thinking")

        def _snip_worker():
            try:
                clean_ocr = (ocr_text or "").strip()
                if clean_ocr:
                    self.hud.brain_badge_changed.emit("Groq ⚡ (OCR)")
                    self.hud.subtitle_received.emit("✂️ Recorte IA", f"Texto extraído ({len(clean_ocr)} chars). Analizando...")
                    reply = self.ai.analyze_snipped_ocr(clean_ocr)
                    self.hud.subtitle_received.emit("✂️ Recorte IA", reply)
                    if hasattr(self, "studio") and self.studio:
                        self.studio.append_chat_message("Tú [Recorte OCR]", clean_ocr[:700])
                        self.studio.append_chat_message("F3nix [Recorte IA]", reply)
                    self.speaker.speak(
                        reply,
                        on_start=lambda: self.hud.state_changed.emit("speaking"),
                        on_finish=lambda: self.hud.state_changed.emit("idle")
                    )
                else:
                    self.hud.brain_badge_changed.emit("Visión 👁️")
                    self.hud.subtitle_received.emit("✂️ Recorte IA", "Sin texto OCR; analizando imagen con Visión...")
                    self._process_streaming_turn(
                        "Analiza y explica de forma clara y directa lo que aparece en este recorte de pantalla.",
                        image_base64=image_base64
                    )
            except Exception as ex:
                logger.error(f"Error analizando recorte de pantalla: {ex}")
                self.hud.subtitle_received.emit("✂️ Error", str(ex))
                self.hud.state_changed.emit("idle")
            finally:
                self._is_ai_busy = False

        threading.Thread(target=_snip_worker, daemon=True).start()

    def on_trigger_audio_summary(self):
        """Inicia o detiene la captura libre y resumen de reuniones/videos (hasta 15 min) con Groq Whisper y auto-tareas."""
        if self.audio_listener.is_recording:
            self.audio_listener.stop()
            self.hud.subtitle_received.emit("F3nix", "⚡ Deteniendo grabación y transcribiendo con Whisper...")
            return

        self.hud.state_changed.emit("listening")
        self.hud.subtitle_received.emit("F3nix", "🎧 Grabando reunión/video (hasta 15m)... Tocá 🎧 de nuevo para detener y resumir.")

        def on_status(msg):
            self.hud.subtitle_received.emit("F3nix", msg)

        def on_tasks_added(tasks_list):
            self.hud.tasks_updated.emit(self.task_manager.get_all_tasks())

        def on_summary_ready(summary):
            self.hud.subtitle_received.emit("F3nix", summary)
            self.studio.append_chat_message("F3nix [Resumen de Audio]", summary)
            # Hablar la conclusión o el resumen
            self.speaker.speak(
                summary,
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )

        def on_finish():
            self.hud.state_changed.emit("idle")

        self.audio_listener.start_listen_and_summarize(
            duration=900,
            on_status=on_status,
            on_summary_ready=on_summary_ready,
            on_finish=on_finish,
            on_tasks_added=on_tasks_added
        )

    def on_turbo_mode_changed(self, enabled: bool):
        """Sincroniza el Modo Turbo entre AIEngine, Council, Launcher y HUD."""
        self.ai.set_turbo_mode(enabled)
        self.council.set_turbo_mode(enabled)
        self.hud.turbo_mode = enabled
        if hasattr(self, "launcher") and hasattr(self.launcher, "btn_turbo"):
            self.launcher.btn_turbo.blockSignals(True)
            self.launcher.btn_turbo.setChecked(enabled)
            self.launcher.btn_turbo.blockSignals(False)

    def on_toggle_turbo(self):
        """Alterna el Modo Turbo desde el HUD y actualiza Studio y Launcher."""
        new_state = not self.ai.turbo_mode
        self.on_turbo_mode_changed(new_state)
        if hasattr(self, "studio") and hasattr(self.studio, "btn_turbo_toggle"):
            self.studio.btn_turbo_toggle.blockSignals(True)
            self.studio.btn_turbo_toggle.setChecked(new_state)
            self.studio.btn_turbo_toggle.blockSignals(False)

    def on_local_only_mode_changed(self, local_only: bool):
        """Sincroniza el switch ⚡ Híbrido Groq vs 🔒 Solo Local (100% Ollama + Voz SAPI5 offline) en todo F3NIX."""
        local_only = bool(local_only)
        self.ai.set_local_only_mode(local_only)
        self.council.set_local_only_mode(local_only)
        self.speaker.set_offline_only(local_only)
        self.hud.local_only_mode = local_only

        # Sincronizar Groq Whisper del listener y del resumidor con privacidad
        if hasattr(self, "listener") and self.listener:
            if local_only:
                self.listener.groq_whisper_enabled = False
            else:
                self.listener.groq_api_key = getattr(self, "_groq_api_key", None)
                self.listener.groq_whisper_enabled = bool(self.listener.groq_api_key and self.config.get("groq_whisper", True))
        if hasattr(self, "audio_listener") and self.audio_listener:
            self.audio_listener.groq_api_key = None if local_only else getattr(self, "_groq_api_key", None)

        if hasattr(self, "studio") and self.studio:
            self.studio.set_local_only_ui_state(local_only, emit_signal=False)
            self.studio.sync_models_and_voices(
                self.ai.list_installed_models(),
                self.ai.current_model,
                self.speaker.current_voice
            )

        self.config["local_only_mode"] = local_only
        save_config(self.config)

    def _get_user_name(self) -> str:
        """Obtiene de forma segura el nombre del usuario configurado."""
        if hasattr(self, "memory") and self.memory and hasattr(self.memory, "get_user_name"):
            return self.memory.get_user_name()
        return "Usuario"

    def _get_salutation(self) -> str:
        """Obtiene de forma segura el título o saludo del usuario."""
        if hasattr(self, "memory") and self.memory and hasattr(self.memory, "get_salutation"):
            return self.memory.get_salutation()
        return "Comandante"

    def on_debate_concluded(self, topic: str, synthesis: str):
        """Notificación auditiva y visual cuando la Mesa Redonda concluye un debate estratégico."""
        try:
            short_topic = topic[:45] + ("..." if len(topic) > 45 else "")
            self.hud.subtitle_received.emit("Mesa Redonda", f"Debate completado: {short_topic}")
            salutation = self._get_salutation()
            self.speaker.speak(
                f"{salutation}, la Mesa Redonda ha concluido su deliberación sobre {short_topic}. El plan maestro está listo en tu Studio.",
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
            # Notificación nativa de Windows (Toast de Sistema)
            if hasattr(self, "tray") and self.tray.isVisible():
                self.tray.showMessage(
                    "🏛️ Mesa Redonda F3NIX",
                    f"Debate completado: {short_topic}\nEl Director ha emitido el Plan Maestro.",
                    QSystemTrayIcon.MessageIcon.Information,
                    6000
                )
        except Exception as e:
            logger.error(f"Error en on_debate_concluded: {e}")

    def on_project_folder_indexed(self, folder_path: str, files_count: int, chunks_count: int):
        """Notificación auditiva y visual cuando se indexa un proyecto con RAG."""
        folder_name = os.path.basename(folder_path)
        msg = f"Proyecto '{folder_name}' indexado ({files_count} archivos, {chunks_count} fragmentos)."
        self.hud.subtitle_received.emit("F3nix RAG", msg)
        self.speaker.speak(
            f"He indexado {files_count} archivos de tu proyecto {folder_name}. Ahora conozco todo tu código.",
            on_start=lambda: self.hud.state_changed.emit("speaking"),
            on_finish=lambda: self.hud.state_changed.emit("idle")
        )

    def toggle_studio(self):
        """Abre o minimiza el Workspace F3NIX Studio con ocultamiento automático del Avatar flotante."""
        if self.studio.isVisible():
            self.studio.hide()
            self.hud.show()
            self.hud.raise_()
        else:
            self.hud.hide()
            self.studio.show()
            self.studio.raise_()
            self.studio.activateWindow()

    def on_studio_closed(self):
        """Restaura automáticamente el avatar flotante cuando F3NIX Studio se cierra o se minimiza."""
        if not self.hud.isVisible():
            self.hud.show()
            self.hud.raise_()

    def on_studio_file_loaded(self, filename: str, content: str):
        """Maneja la carga o remoción de archivos desde el visor del Studio."""
        if filename and content:
            self.ai.load_document(filename, content)
            self.hud.subtitle_received.emit("F3nix", f"Documento '{filename}' cargado.")
        else:
            self.ai.active_document = None
            self.ai.active_document_name = None

    def on_voice_changed(self, voice_id: str):
        """Actualiza el timbre de voz, lo persiste en configuración y memoria permanente, y confirma oralmente."""
        self.speaker.set_voice(voice_id)
        self.hud.current_voice = voice_id
        self.config["voice_tts"] = voice_id
        save_config(self.config)

        # Guardar en la Bóveda de Memoria permanente
        if hasattr(self.ai, "memory") and self.ai.memory:
            self.ai.memory.data["preferred_voice"] = voice_id
            self.ai.memory._save()

        self.studio.sync_models_and_voices(
            self.ai.list_installed_models(),
            self.ai.current_model,
            voice_id
        )
        voice_names = {
            "es-AR-TomasNeural": "Tomás de Argentina",
            "es-AR-ElenaNeural": "Elena de Argentina",
            "es-MX-JorgeNeural": "Jorge de México",
            "es-ES-AlvaroNeural": "Álvaro de España",
            "es-ES-ElviraNeural": "Elvira de España",
            "es-MX-DaliaNeural": "Dalia de México"
        }
        friendly_name = voice_names.get(voice_id, voice_id)
        self.speaker.speak(
            f"Voz configurada a {friendly_name}. Guardada en tu memoria permanente.",
            on_start=lambda: self.hud.state_changed.emit("speaking"),
            on_finish=lambda: self.hud.state_changed.emit("idle")
        )

    def on_file_dropped(self, file_path: str):
        """Lee y almacena el documento arrastrado al avatar."""
        try:
            filename = os.path.basename(file_path)
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()

            self.ai.load_document(filename, content)
            self.studio.set_active_document(filename, content)
            msg = f"Documento '{filename}' cargado ({len(content)} caracteres)."
            self.hud.subtitle_received.emit("F3nix", msg)
            self.speaker.speak(
                f"He cargado el archivo {filename}. Pregúntame lo que necesites sobre él.",
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
        except Exception as e:
            logger.error(f"Error cargando archivo arrastrado: {e}")
            self.hud.subtitle_received.emit("Error", f"No se pudo leer el archivo: {e}")

    def on_timer_finished(self, label: str):
        """Notificación visual y por voz cuando expira un temporizador o pomodoro."""
        try:
            logger.info(f"Temporizador concluido: {label}")
            self.hud.state_changed.emit("alarm")
            user_name = self._get_user_name()
            alert_text = f"¡Atención {user_name}! Tu {label} ha concluido."
            self.hud.subtitle_received.emit("⏰ ALARMA", alert_text)
            self.speaker.speak(
                alert_text,
                on_start=lambda: self.hud.state_changed.emit("alarm"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
        except Exception as e:
            logger.error(f"Error en on_timer_finished: {e}")

    def on_reminder_triggered(self, item: Dict[str, Any]):
        """Dispara alarma visual, notificación y voz cuando vence un recordatorio persistente."""
        try:
            label = (item.get("label") or "Recordatorio programado").strip()
            hour = item.get("hour", 0)
            minute = item.get("minute", 0)
            logger.info(f"Recordatorio disparado ({hour:02d}:{minute:02d}): {label}")
            self.hud.state_changed.emit("alarm")

            user_name = self._get_user_name()
            salutation = self._get_salutation()
            if any(k in label.lower() for k in ["briefing", "reporte del día", "reporte del dia", "mi reporte"]):
                from core.f3nix_tools import F3nixTools
                speech_text = F3nixTools.generate_executive_briefing(
                    user_name=user_name,
                    salutation=salutation,
                    task_manager=self.task_manager
                )
            else:
                speech_text = f"¡Recordatorio de las {hour:02d}:{minute:02d}, {user_name}! {label}"

            self.hud.subtitle_received.emit("⏰ RECORDATORIO", speech_text)
            if hasattr(self, "studio") and self.studio:
                self.studio.append_chat_message("⏰ Recordatorio F3NIX", speech_text)
                self.studio.log_activity("Recordatorios", f"Alarma {hour:02d}:{minute:02d}", label)
            self.speaker.speak(
                speech_text,
                on_start=lambda: self.hud.state_changed.emit("alarm"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
        except Exception as e:
            logger.error(f"Error en on_reminder_triggered: {e}")

    def open_command_deck(self):
        """Abre el panel de control y casos de uso rápidos."""
        if hasattr(self, "_command_deck_dialog") and self._command_deck_dialog and self._command_deck_dialog.isVisible():
            self._command_deck_dialog.raise_()
            self._command_deck_dialog.activateWindow()
            return
        self._command_deck_dialog = CommandDeckDialog(parent=self.hud)
        self._command_deck_dialog.action_triggered.connect(self.on_transcription_ready)
        self._command_deck_dialog.exec()

    def open_quick_guide(self):
        """Abre la guía visual interactiva de comandos y superpoderes de forma segura y fluida."""
        if hasattr(self, "_quick_guide_dialog") and self._quick_guide_dialog and self._quick_guide_dialog.isVisible():
            self._quick_guide_dialog.raise_()
            self._quick_guide_dialog.activateWindow()
            return
        self._quick_guide_dialog = QuickGuideDialog(parent=self.hud)
        self._quick_guide_dialog.show()
        self._quick_guide_dialog.raise_()
        self._quick_guide_dialog.activateWindow()

    def open_model_store(self):
        """Abre la tienda/centro de descargas gráfico de modelos."""
        if hasattr(self, "_model_store_dialog") and self._model_store_dialog and self._model_store_dialog.isVisible():
            self._model_store_dialog.raise_()
            self._model_store_dialog.activateWindow()
            return
        installed = self.ai.list_installed_models()
        self._model_store_dialog = ModelDownloaderDialog(installed_models=installed, parent=self.hud)
        self._model_store_dialog.model_installed.connect(self.on_new_model_downloaded)
        self._model_store_dialog.exec()

    def _ensure_environment_health(self):
        """Diagnostica rutas, repara posibles discos desconectados y arranca Ollama si está apagado."""
        heal_res = EnvironmentDoctor.check_and_heal_ollama_path()
        if heal_res.get("healed"):
            logger.info("Doctor F3NIX: Se repararon rutas de modelos automáticamente.")
            for reason in heal_res.get("reasons", []):
                logger.info(f"Doctor F3NIX: {reason}")

        if not EnvironmentDoctor.is_ollama_running():
            logger.info("Doctor F3NIX: Ollama está apagado. Intentando iniciar servicio en segundo plano...")
            ok, msg = EnvironmentDoctor.auto_start_ollama(wait_seconds=6)
            if ok:
                logger.info("Doctor F3NIX: Motor Ollama iniciado con éxito.")
            else:
                logger.warning(f"Doctor F3NIX: {msg}")

    def open_environment_doctor(self):
        """Abre la ventana interactiva del Doctor F3NIX para salud y diagnóstico del sistema."""
        if hasattr(self, "_doctor_dialog") and self._doctor_dialog and self._doctor_dialog.isVisible():
            self._doctor_dialog.raise_()
            self._doctor_dialog.activateWindow()
            return
        self._doctor_dialog = EnvironmentDoctorDialog(parent=self.hud)
        self._doctor_dialog.open_model_store_requested.connect(self.open_model_store)
        self._doctor_dialog.exec()

    def on_new_model_downloaded(self, model_name: str):
        """Notifica cuando se completa la descarga de un modelo."""
        installed = self.ai.list_installed_models()
        self.hud.available_models = installed
        self.studio.sync_models_and_voices(installed, self.ai.current_model, self.speaker.current_voice)
        self.speaker.speak(
            f"El nuevo cerebro {model_name} ha sido instalado exitosamente. Ya puedes seleccionarlo.",
            on_start=lambda: self.hud.state_changed.emit("speaking"),
            on_finish=lambda: self.hud.state_changed.emit("idle")
        )

    def on_model_changed(self, model_name: str):
        """Cambia el cerebro de IA, lo persiste en configuración y memoria, y confirma por voz."""
        self.ai.set_model(model_name)
        self.hud.active_model = model_name
        self.config["model"] = model_name
        save_config(self.config)

        # Guardar en la Bóveda de Memoria permanente
        if hasattr(self.ai, "memory") and self.ai.memory:
            self.ai.memory.data["preferred_model"] = model_name
            self.ai.memory._save()

        self.studio.sync_models_and_voices(
            self.ai.list_installed_models(),
            model_name,
            self.speaker.current_voice
        )
        confirm_msg = f"Cerebro cambiado a {model_name}. Preferencia guardada."
        self.speaker.speak(
            confirm_msg,
            on_start=lambda: self.hud.state_changed.emit("speaking"),
            on_finish=lambda: self.hud.state_changed.emit("idle")
        )

    def analyze_clipboard_now(self):
        """Acción rápida para analizar el portapapeles actual."""
        clip_text = QApplication.clipboard().text()
        if not clip_text or not clip_text.strip():
            self.hud.subtitle_received.emit("Aviso", "El portapapeles está vacío. Copia algo con Ctrl+C primero.")
            return
        prompt = "Analiza y resume de forma concisa lo que tengo copiado en el portapapeles."
        self.on_transcription_ready(prompt)

    def on_start_listening(self):
        """Se activa al presionar F12."""
        logger.info("PTT activado (escuchando...)")
        self.speaker.stop()
        self.hud.state_changed.emit("listening")
        try:
            from core.f3nix_tools import F3nixTools
            F3nixTools.play_sound_chime("start")
        except Exception:
            pass

    def on_stop_listening(self):
        """Se activa al soltar F12."""
        logger.info("PTT liberado (procesando...)")
        self.hud.state_changed.emit("thinking")
        try:
            from core.f3nix_tools import F3nixTools
            F3nixTools.play_sound_chime("stop")
        except Exception:
            pass

    def on_listener_error(self, error_msg: str):
        """Se activa si hubo silencio o fallo en reconocimiento."""
        self.hud.subtitle_received.emit("Aviso", error_msg)
        self.hud.state_changed.emit("idle")

    def on_transcription_ready(self, user_text: str):
        """Se activa cuando el usuario habla o escribe un mensaje."""
        clean_text = user_text.strip()
        if not clean_text:
            return

        logger.info(f"Usuario: {clean_text}")
        self.hud.subtitle_received.emit("Tú", clean_text)
        self.studio.append_chat_message("Tú", clean_text)
        if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
            self.call_dialog.user_speech_received.emit(clean_text)

        # Si ya hay una consulta en proceso, notificar y no saturar CPU con hilos paralelos
        if self._is_ai_busy:
            self.hud.subtitle_received.emit("F3nix", "Un momento, sigo procesando tu consulta anterior...")
            return

        self._is_ai_busy = True
        self.hud.state_changed.emit("thinking")

        # 1. Chequeo de comando de voz para Tareas To-Do
        voice_task = TaskManager.parse_voice_task(clean_text)
        if voice_task:
            self.task_manager.add_task(voice_task)
            self.hud.update_tasks(self.task_manager.get_all_tasks())
            user_name = self._get_user_name()
            msg = f"Anotado en tus tareas: «{voice_task}», {user_name}."
            self.hud.subtitle_received.emit("F3nix", msg)
            self.studio.append_chat_message("F3nix", msg)
            self._is_ai_busy = False
            self.speaker.speak(
                msg,
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
            return

        # 2. Chequeo de comando de voz para Resumen de Audio del Sistema (Videos / Reuniones)
        audio_sum_triggers = [
            "resume el video", "resumir el video", "resume la reunión", "resumir la reunión",
            "resume la reunion", "resumir la reunion", "resume el audio", "resumir el audio",
            "resume lo que suena", "resumir lo que suena", "resume lo que se escucha",
            "resumen del video", "resumen de la reunión", "resumen de la reunion"
        ]
        if any(ast in clean_text.lower() for ast in audio_sum_triggers):
            self._is_ai_busy = False
            self.on_trigger_audio_summary()
            return

        # 3. Si el usuario pide ayuda o comandos
        help_triggers = [
            "qué puedes hacer", "que puedes hacer", "ayuda", "cómo te uso", "como te uso",
            "comandos", "qué sabes hacer", "que sabes hacer", "tutorial", "en qué me puedes ayudar",
            "en que me puedes ayudar", "en qué me pods ayudar", "en que me pods ayudar",
            "en qué me podés ayudar", "en que me podes ayudar", "superpoderes", "super poderes"
        ]
        if any(ht in clean_text.lower() for ht in help_triggers):
            msg = "He abierto en tu pantalla la guía rápida de superpoderes y comandos."
            self.hud.subtitle_received.emit("F3nix", msg)
            self.studio.append_chat_message("F3nix", msg)
            self._is_ai_busy = False
            self.speaker.speak(
                msg,
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )
            self.open_quick_guide()
            return

        # Capturar el portapapeles en el hilo principal de Qt de forma segura
        clip_content = QApplication.clipboard().text()

        # Consultar a la IA en un hilo separado
        threading.Thread(
            target=self._process_ai_turn,
            args=(clean_text, clip_content),
            daemon=True
        ).start()

    def _process_ai_turn(self, user_text: str, clip_content: str = ""):
        try:
            is_dictation = any(user_text.lower().startswith(p) for p in ["escribe: ", "dicta: ", "redacta: ", "escribe ", "dicta "])

            if is_dictation:
                reply = self.ai.chat(user_text, clipboard_text=clip_content)
                self.hud.subtitle_received.emit("F3nix", reply)
                self.studio.append_chat_message("F3nix", reply)
                from core.f3nix_tools import F3nixTools
                F3nixTools.type_into_active_window(reply)
                user_name = self._get_user_name()
                self.speaker.speak(
                    f"Texto escrito en tu cursor, {user_name}.",
                    on_start=lambda: self.hud.state_changed.emit("speaking"),
                    on_finish=lambda: self.hud.state_changed.emit("idle")
                )
                return

            self._process_streaming_turn(user_text, clip_content=clip_content)

        except Exception as e:
            logger.error(f"Error en _process_ai_turn: {e}", exc_info=True)
            self.hud.subtitle_received.emit("F3nix", f"Error: {str(e)}")
            self.hud.state_changed.emit("idle")
        finally:
            self._is_ai_busy = False

    def _process_streaming_turn(self, user_text: str, clip_content: str = "", image_base64: Optional[str] = None):
        """Procesa una consulta en streaming: tokens en vivo en UI y audio fluido sin cortes."""
        import queue
        is_friend = getattr(self.ai, "friend_mode", False)
        sentence_queue = queue.Queue()

        def sentence_generator():
            while True:
                item = sentence_queue.get()
                if item is None:
                    break
                yield item

        # En modo estándar de escritorio usamos speak_stream; en modo llamada/amigo sintetizamos
        # la respuesta concisa como una sola pista continua para evitar pausas y cortes entre frases.
        if not is_friend:
            self.speaker.speak_stream(
                sentence_generator(),
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )

        full_reply = ""
        self._cancel_requested = False
        try:
            for chunk in self.ai.chat_stream(
                user_text,
                clipboard_text=clip_content,
                image_base64=image_base64
            ):
                if getattr(self, "_cancel_requested", False):
                    logger.info("Inferencia en streaming abortada por Kill-Switch.")
                    break
                c_type = chunk.get("type")
                if c_type == "meta":
                    brain = chunk.get("brain", "")
                    if brain:
                        self.hud.brain_badge_changed.emit(brain)
                elif c_type == "thought_token":
                    t_text = chunk.get("thought_text", "")
                    snippet = "..." + t_text[-80:] if len(t_text) > 80 else t_text
                    self.hud.subtitle_received.emit("🧠 Razonando...", snippet.replace("\n", " "))
                elif c_type == "thought":
                    # Razonamiento interno concluido; pasa a la respuesta limpia sintetizada
                    pass
                elif c_type == "token":
                    full_reply = chunk.get("full_text", "")
                    sender_title = "F3nix Amigo ☕" if is_friend else "F3nix"
                    self.hud.subtitle_received.emit(sender_title, full_reply)
                    if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
                        self.call_dialog.assistant_speech_received.emit(full_reply, False)
                elif c_type == "sentence":
                    sentence_text = chunk.get("content", "")
                    if sentence_text and not is_friend:
                        sentence_queue.put(sentence_text)
                elif c_type == "plan_steps":
                    steps = chunk.get("steps", [])
                    self.hud.tasks_updated.emit(self.task_manager.get_all_tasks())
                    self.hud.subtitle_received.emit("F3nix Planificador", f"🎯 {len(steps)} tareas cargadas en tu lista.")
                elif c_type == "auto_memory":
                    fact = chunk.get("fact", "")
                    self.hud.subtitle_received.emit("💾 Auto-Memoria", f"Guardado: {fact}")
                elif c_type == "error":
                    err_msg = chunk.get("content", "")
                    self.hud.subtitle_received.emit("F3nix", err_msg)
                    if not is_friend:
                        sentence_queue.put(err_msg)
        finally:
            sentence_queue.put(None)  # Notificar fin al reproductor

        if full_reply:
            sender_title = "F3nix Amigo ☕" if is_friend else "F3nix"
            self.studio.append_chat_message(sender_title, full_reply)
            if hasattr(self, "call_dialog") and self.call_dialog and self.call_dialog.isVisible():
                self.call_dialog.assistant_speech_received.emit(full_reply, True)

            if is_friend and not getattr(self, "_cancel_requested", False):
                # En modo llamada: sintetizar y reproducir toda la respuesta continua sin cortes ni pausas
                is_muted = getattr(self.call_dialog, "is_muted", False) if (hasattr(self, "call_dialog") and self.call_dialog) else False
                if not is_muted:
                    self.speaker.speak(
                        full_reply,
                        on_start=lambda: (self.hud.state_changed.emit("speaking"), self._emit_call_state("speaking")),
                        on_finish=lambda: (self.hud.state_changed.emit("idle"), self._emit_call_state("listening"))
                    )
                else:
                    self._emit_call_state("listening")

    def start(self):
        """Arranca el HUD, el escuchador PTT y el planificador persistente de recordatorios."""
        self.hud.show()
        self.listener.start()
        if hasattr(self.ai, "reminder_manager") and self.ai.reminder_manager:
            self.ai.reminder_manager.start(self.on_reminder_triggered)

        if not EnvironmentDoctor.is_ollama_running():
            self.hud.subtitle_received.emit("F3NIX", "Iniciando servicio de IA local en segundo plano...")
            ok, msg = EnvironmentDoctor.auto_start_ollama(wait_seconds=6)
            if not ok:
                self.hud.subtitle_received.emit("Doctor F3NIX", "Ollama no pudo iniciarse automáticamente. Abriendo diagnóstico...")
                self.open_environment_doctor()
            else:
                installed_models = self.ai.list_installed_models()
                self.hud.available_models = installed_models
                self.hud.active_model = self.ai.current_model
                self.studio.sync_models_and_voices(installed_models, self.ai.current_model, self.speaker.current_voice)

        if not self.hud.available_models:
            welcome_msg = "Bienvenido a F3nix. Selecciona un cerebro de IA para comenzar."
            self.hud.subtitle_received.emit("F3nix", welcome_msg)
            # Abrir automáticamente el centro de descargas para nuevos usuarios
            self.open_model_store()
        else:
            welcome_msg = "Proyecto F3nix en línea. Mantén presionada la tecla F12 para hablar."
            self.hud.subtitle_received.emit("F3nix", welcome_msg)
            self.speaker.speak(
                welcome_msg,
                on_start=lambda: self.hud.state_changed.emit("speaking"),
                on_finish=lambda: self.hud.state_changed.emit("idle")
            )

    def shutdown(self):
        """Cierra de forma limpia todos los subprocesos."""
        logger.info("Cerrando Proyecto F3nix...")
        if hasattr(self, "tray"):
            try:
                self.tray.hide()
            except Exception:
                pass
        self.listener.stop()
        self.speaker.stop()
        if hasattr(self.ai, "reminder_manager") and self.ai.reminder_manager:
            self.ai.reminder_manager.stop()
        try:
            self.hud.hide()
            self.studio.hide()
        except Exception:
            pass
        QApplication.quit()
        os._exit(0)

def _global_exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.critical("Excepción no controlada:", exc_info=(exc_type, exc_value, exc_traceback))

def main():
    sys.excepthook = _global_exception_handler
    config = load_config()
    app = QApplication(sys.argv)
    app.setApplicationName("Proyecto F3nix")
    app.setQuitOnLastWindowClosed(False)

    thruster = ThrusterApp(config)
    thruster.start()

    sys.exit(app.exec())

if __name__ == "__main__":
    main()
