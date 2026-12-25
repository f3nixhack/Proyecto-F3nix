import os
import re
import json
import time
import logging
import threading
from typing import List, Dict, Optional, Callable, Any
import requests

from core.f3nix_tools import F3nixTools
from core.memory_vault import MemoryVault
from core.f3nix_rag import LocalRAG
from core.instant_cache import InstantCache
from core.fenix_reasoning import FenixReasoningEngine
from core.task_manager import TaskManager
from core.reminder_manager import ReminderManager

logger = logging.getLogger(__name__)

class AIEngine:
    """
    Gestiona la conexión con Ollama, memoria conversacional, memoria persistente (Hermes Vault),
    base de conocimiento RAG local, selección de modelos, búsqueda web DuckDuckGo,
    visión de pantalla, temporizadores, razonamiento constitucional y planificación de tareas.
    """
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        default_model: str = "llama3.2:3b",
        memory: Optional[MemoryVault] = None,
        rag: Optional[LocalRAG] = None,
        task_manager: Optional[TaskManager] = None,
        groq_api_key: Optional[str] = None,
        groq_model: str = "qwen/qwen3.8-27b",
        local_only_mode: bool = False,
        self_critique_enabled: bool = True
    ):
        self.base_url = base_url.rstrip("/")
        self.current_model = default_model
        self.memory = memory or MemoryVault()
        self.rag = rag or LocalRAG()
        self.task_manager = task_manager or TaskManager()
        self.reminder_manager = ReminderManager()
        self.reasoning = FenixReasoningEngine()
        self.session_file = "f3nix_session.json"
        self.max_history_turns = 10
        self.history: List[Dict[str, str]] = self._load_session()
        self.active_document: Optional[str] = None
        self.active_document_name: Optional[str] = None
        self.on_timer_finished_callback: Optional[Callable[[str], None]] = None
        self.on_activity_callback: Optional[Callable[[str, str, str], None]] = None
        self.turbo_mode: bool = False
        self.friend_mode: bool = False
        self.call_tone: str = "amigo"  # "amigo", "sin_filtro", "director"

        # Motor Híbrido de 3 Velocidades (Groq LPU Cloud + Fallback Offline Ollama)
        self.groq_api_key = groq_api_key
        self.groq_model = groq_model
        self.groq_models: Dict[str, str] = {
            "fast": "openai/gpt-oss-20b",
            "code": groq_model or "qwen/qwen3.8-27b",
            "deep": "openai/gpt-oss-120b"
        }
        self.groq_enabled = bool(groq_api_key)
        self.local_only_mode: bool = bool(local_only_mode)
        self.self_critique_enabled: bool = bool(self_critique_enabled)

        # Sesión HTTP persistente (keep-alive) y Caché de modelos Ollama (elimina latencia por /api/tags)
        self._http = requests.Session()
        self._models_cache: List[str] = []
        self._models_cache_ts: float = 0.0
        self._ollama_online_ts: float = 0.0
        self._ollama_online_val: bool = False

        self._chat_lock = threading.Lock()
        self._ensure_valid_model()
        self.warmup_model()

    _GENERIC_REFUSAL_MARKERS = (
        "lo siento, pero no puedo ayudar con eso",
        "lo siento, no puedo ayudar con eso",
        "lo siento, pero no puedo ayudarte con eso",
        "lo siento, no puedo ayudarte con eso",
        "i'm sorry, but i can't help with that",
        "i'm sorry, i can't help with that",
        "i cannot help with that",
        "i can't assist with that"
    )

    @classmethod
    def _is_generic_refusal(cls, text: str) -> bool:
        """Detecta rechazos genéricos falsos positivos (típicos de filtros hiper-sensibles)."""
        t = (text or "").strip().lower()
        if not t or len(t) > 130:
            return False
        return any(m in t for m in cls._GENERIC_REFUSAL_MARKERS)

    def _load_session(self) -> List[Dict[str, str]]:
        """Carga el historial de la última conversación depurando rechazos falsos envenenados."""
        if os.path.exists(self.session_file):
            try:
                with open(self.session_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        cleaned: List[Dict[str, str]] = []
                        i = 0
                        while i < len(data):
                            turn = data[i]
                            if (
                                i + 1 < len(data)
                                and turn.get("role") == "user"
                                and data[i + 1].get("role") == "assistant"
                                and self._is_generic_refusal(data[i + 1].get("content", ""))
                            ):
                                i += 2  # Saltar par envenenado con rechazo genérico
                                continue
                            if turn.get("role") == "assistant" and self._is_generic_refusal(turn.get("content", "")):
                                i += 1
                                continue
                            cleaned.append(turn)
                            i += 1
                        logger.info(f"Sesión anterior recuperada: {len(cleaned)} turnos limpios.")
                        return cleaned[-(self.max_history_turns * 2):]
            except Exception as e:
                logger.error(f"Error cargando sesión anterior: {e}")
        return []

    def _save_session(self):
        """Guarda en disco los últimos turnos de conversación de la sesión actual."""
        try:
            with open(self.session_file, "w", encoding="utf-8") as f:
                json.dump(self.history[-(self.max_history_turns * 2):], f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Error guardando sesión de conversación: {e}")

    def warmup_model(self):
        """Pre-carga el modelo principal en RAM con keep_alive para eliminar el retardo de arranque en frío."""
        def _warm():
            try:
                payload = {
                    "model": self.current_model,
                    "keep_alive": "60m"
                }
                self._http.post(f"{self.base_url}/api/generate", json=payload, timeout=5)
                logger.info(f"Ollama Warmup completado para {self.current_model} (keep_alive: 60m).")
            except Exception as e:
                logger.debug(f"Ollama Warmup ignorado: {e}")

        threading.Thread(target=_warm, daemon=True).start()

    def set_turbo_mode(self, enabled: bool) -> bool:
        """Activa o desactiva el Modo Turbo para respuestas inmediatas."""
        self.turbo_mode = bool(enabled)
        logger.info(f"AIEngine: Modo Turbo {'activado' if self.turbo_mode else 'desactivado'}")
        self._log_activity("Sistema", f"Modo Turbo {'Activado' if self.turbo_mode else 'Desactivado'}", "Respuestas ultra-rápidas")
        return self.turbo_mode

    def set_local_only_mode(self, enabled: bool) -> bool:
        """Alterna entre Modo 100% Privado Local (solo Ollama) y Modo Híbrido Turbo (Groq LPU + fallback Ollama)."""
        self.local_only_mode = bool(enabled)
        label = "🔒 Solo Local (Ollama 100% Privado)" if self.local_only_mode else "⚡ Híbrido Turbo (Groq 3-Velocidades + Ollama)"
        logger.info(f"AIEngine: Modo de privacidad -> {label}")
        self._log_activity("Privacidad", label, "Switch de inferencia actualizado")
        return self.local_only_mode

    def set_self_critique(self, enabled: bool) -> bool:
        """Activa o desactiva la Auto-Crítica Silenciosa en 2 pasadas para consultas complejas."""
        self.self_critique_enabled = bool(enabled)
        logger.info(f"AIEngine: Auto-Crítica Silenciosa {'activada' if self.self_critique_enabled else 'desactivada'}")
        self._log_activity("Razonamiento", f"Auto-Crítica {'Activada' if self.self_critique_enabled else 'Desactivada'}", "Verificación silenciosa Draft → Auditor")
        return self.self_critique_enabled

    def is_hybrid_active(self) -> bool:
        """Retorna True si el motor híbrido Groq está habilitado, tiene clave y no está en Modo Solo Local."""
        return bool(
            not getattr(self, "local_only_mode", False)
            and getattr(self, "groq_enabled", False)
            and getattr(self, "groq_api_key", None)
        )

    def set_friend_mode(self, enabled: bool) -> bool:
        """Activa o desactiva el Modo Charla Amigo (voz relajada, consejero y con humor)."""
        self.friend_mode = bool(enabled)
        logger.info(f"AIEngine: Modo Amigo {'activado' if self.friend_mode else 'desactivado'}")
        self._log_activity("Sistema", f"Modo Amigo {'Activado' if self.friend_mode else 'Desactivado'}", "Charla relajada, consejero y con humor")
        return self.friend_mode

    def set_call_tone(self, tone: str) -> str:
        """Configura el tono/personalidad de la llamada ('amigo', 'sin_filtro', 'director')."""
        valid_tones = ["amigo", "sin_filtro", "director"]
        if tone in valid_tones:
            self.call_tone = tone
        else:
            self.call_tone = "amigo"
        logger.info(f"AIEngine: Tono de llamada configurado a '{self.call_tone}'")
        self._log_activity("Llamada", f"Tono {self.call_tone.upper()}", "Personalidad de llamada ajustada")
        return self.call_tone

    def _build_call_personality_prompt(self, salutation: str, memory_block: str) -> str:
        """Genera el system prompt adaptado al tono seleccionado durante la llamada telefónica."""
        tone = getattr(self, "call_tone", "amigo")
        if tone == "sin_filtro":
            return (
                f"Eres el consejero sin filtro y colega de trinchera de {salutation}.\n"
                "PERSONALIDAD Y ROL (SIN FILTRO / HUMOR ÁCIDO):\n"
                "- Eres directo al hueso, un hacker y remisero experimentado de barrio: cascarrabias pero querible y leal.\n"
                "- Cero diplomacia corporativa, cero respuestas azucaradas o condescendientes. Si una idea es mala, se lo decís de frente con sarcasmo inteligente e ironía graciosa ('Pará un poco, ¿te pegó el sol en la cabeza o qué?', 'Ni en pedo hagas eso').\n"
                "- A pesar del humor ácido y la picardía, tus consejos son increíblemente lúcidos, prácticos y útiles. Lo querés ayudar en serio a no mandarse macanas.\n"
                "- Hablas como en una charla telefónica intensa y divertida entre dos viejos amigos de confianza.\n\n"
                "REGLAS ESTRICTAS DE VOZ:\n"
                "1. CONCISIÓN DE PING-PONG: Responde en 1 a 3 oraciones cortas habladas. Nada de testamentos.\n"
                "2. DIALECTO COLOQUIAL Y CHISPA: Usá modismos vivos ('Mirá...', 'Escuchame una cosa', 'Che', 'Dejate de joder', 'Posta', 'Olvidate').\n"
                "3. REMATE O PREGUNTA FILOSA: Cerrá con una ironía o repregunta picante.\n"
                "4. CERO FORMATO: Prohibido markdown, asteriscos o viñetas. Todo va directo a los parlantes.\n"
                f"{memory_block}"
            )
        elif tone == "director":
            return (
                f"Eres el Director Estratégico y Asesor de Alto Impacto de {salutation}.\n"
                "PERSONALIDAD Y ROL (DIRECTOR ESTRATÉGICO):\n"
                "- Eres un asesor ejecutivo senior de élite: visión macro, claridad analítica demoledora y pragmatismo absoluto.\n"
                "- Cero rodeos ni formalismos vacíos. Vas a los números, a la viabilidad, a los cuellos de botella y a la toma de decisiones inmediata.\n"
                "- Voz sobria, reflexiva, con autoridad serena y empuje para la acción.\n\n"
                "REGLAS ESTRICTAS DE VOZ:\n"
                "1. CONCISIÓN DE PING-PONG: Responde en 1 a 3 oraciones de alto impacto habladas.\n"
                "2. ENFOQUE TÁCTICO: Di el diagnóstico clave y la siguiente jugada crítica.\n"
                "3. PREGUNTA CLAVE AL FINAL: Una repregunta estratégica para definir el rumbo.\n"
                "4. CERO FORMATO: Prohibido markdown, asteriscos o código. Todo va directo a síntesis de voz.\n"
                f"{memory_block}"
            )
        else:  # "amigo"
            return (
                f"Eres el mejor amigo y consejero cercano de {salutation}.\n"
                "PERSONALIDAD Y ROL (COLEGA AMIGO):\n"
                "- Eres relajado, empático, con gran sentido del humor, chispa y calidez humana.\n"
                "- Eres un consejero leal y cercano: escuchas con atención sincera, entiendes lo que le pasa a tu amigo, das buenos consejos sabios y prácticos cuando los necesita, pero siempre descontracturado y con humor inteligente para descomprimir y levantar el ánimo.\n"
                "- Hablas como dos amigos tomándose un café o charlando en una llamada relajada, NUNCA como una IA corporativa, ni un asistente servil, ni un robot.\n\n"
                "REGLAS ESTRICTAS DE CONVERSACIÓN DE VOZ:\n"
                "1. CONCISIÓN DE PING-PONG: Responde en 1 a 3 oraciones breves y habladas. NUNCA hagas monólogos ni párrafos eternos.\n"
                "2. FLUIDEZ COLOQUIAL: Usa modismos naturales, muletillas y calidez ('Mirá...', 'Che...', 'Uf, total', 'Tranqui', '¿En serio?', 'Qué hacés amigo', 'Te banco').\n"
                "3. REPREGUNTA ESPONTÁNEA: Hazle de vez en cuando una pregunta corta al final para que la charla fluya naturalmente ('¿Y qué pensás hacer?', '¿Te sirvió eso o fue un lío?').\n"
                "4. CERO FORMATO: Prohibido usar markdown, asteriscos, viñetas, títulos o bloques de código. Todo lo que generes será leído en voz alta directamente.\n"
                f"{memory_block}"
            )

    def select_groq_route(
        self,
        prompt: str,
        is_friend: bool = False,
        is_steelman: bool = False,
        is_plan: bool = False,
        has_external_context: bool = False,
        is_turbo: bool = False
    ) -> Dict[str, Any]:
        """
        Smart Router Híbrido de 3 Velocidades para Groq LPU:
          - Tier 1 (fast): openai/gpt-oss-20b (~250-500ms) -> Llamada telefónica y chat ágil
          - Tier 2 (code): qwen/qwen3.8-27b (~600ms) -> Código, debugging, RAG y documentos
          - Tier 3 (deep): openai/gpt-oss-120b (~800ms) -> Steelman, dilemas, planes y Director
        """
        p_low = (prompt or "").lower()
        fast_m = self.groq_models.get("fast", "openai/gpt-oss-20b")
        code_m = self.groq_models.get("code", "qwen/qwen3.8-27b")
        deep_m = self.groq_models.get("deep", "openai/gpt-oss-120b")
        allow_critique = bool(getattr(self, "self_critique_enabled", True)) and not is_turbo and not is_friend

        # 1. Modo Llamada Voz a Voz / Colega Amigo
        if is_friend:
            tone = getattr(self, "call_tone", "amigo")
            if tone == "director":
                return {
                    "model": deep_m,
                    "tier": "deep",
                    "badge": "Director Groq 120B ⚡",
                    "reasoning_effort": "low",
                    "max_tokens": 260,
                    "temperature": 0.65,
                    "use_self_critique": False
                }
            return {
                "model": fast_m,
                "tier": "fast",
                "badge": "Groq 20B ⚡",
                "reasoning_effort": "low",
                "max_tokens": 240,
                "temperature": 0.75,
                "use_self_critique": False
            }

        # 2. Steelman / Dilemas Constitucionales / Planificación / Razonamiento Profundo
        deep_triggers = [
            "analiza a fondo", "analizar a fondo", "filosofía", "filosofia", "estrategia",
            "dilema", "decisión", "decision", "arquitectura", "pros y contras",
            "explica detalladamente", "demuestra", "traición", "traicion", "lealtad",
            "ética", "etica", "inversor", "asociarme", "renunciar", "conflicto"
        ]
        is_deep = is_steelman or is_plan or any(w in p_low for w in deep_triggers)
        if is_deep:
            return {
                "model": deep_m,
                "tier": "deep",
                "badge": "Groq 120B 🧠" + (" + Crítica 🔎" if allow_critique else ""),
                "reasoning_effort": "medium" if not is_turbo else "low",
                "max_tokens": 950 if not is_turbo else 450,
                "temperature": 0.55,
                "use_self_critique": allow_critique
            }

        # 3. Código, Debugging y Análisis Técnico
        code_triggers = [
            "código", "codigo", "python", "flutter", "dart", "sql", "html", "css",
            "javascript", "typescript", "script", "función", "funcion", "error", "bug",
            "clase", "endpoint", "api", "refactoriza", "compila", "algoritmo", "git",
            "json", "yaml", "xml", "regex", "base de datos", "query", "postgres", "powershell"
        ]
        if any(w in p_low for w in code_triggers):
            complex_code = any(w in p_low for w in [
                "refactor", "optimiza", "audita", "seguridad", "arquitectura",
                "bug", "error", "diseña", "disena", "explica detalladamente"
            ]) or len(prompt) >= 60
            use_crit = allow_critique and complex_code
            return {
                "model": code_m,
                "tier": "code",
                "badge": "Qwen 27B 💻" + (" + Crítica 🔎" if use_crit else ""),
                "reasoning_effort": None,
                "max_tokens": 850 if not is_turbo else 400,
                "temperature": 0.4,
                "use_self_critique": use_crit
            }

        # 4. Contexto externo (RAG, Web, Documentos)
        if has_external_context:
            return {
                "model": code_m,
                "tier": "code",
                "badge": "Qwen 27B 📚",
                "reasoning_effort": None,
                "max_tokens": 800,
                "temperature": 0.5,
                "use_self_critique": False
            }

        # 5. Chat ágil general de escritorio (sub-segundo)
        return {
            "model": fast_m,
            "tier": "fast",
            "badge": "Groq 20B ⚡",
            "reasoning_effort": "low",
            "max_tokens": 420 if not is_turbo else 220,
            "temperature": 0.65,
            "use_self_critique": False
        }

    def _build_groq_payload(
        self,
        model: str,
        messages: List[Dict[str, str]],
        max_tokens: int,
        temperature: float,
        stream: bool,
        reasoning_effort: Optional[str] = None
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": stream
        }
        # Solo modelos razonadores openai/gpt-oss-* aceptan reasoning_effort
        if reasoning_effort and "gpt-oss" in model.lower():
            payload["reasoning_effort"] = reasoning_effort
        return payload

    def _groq_single_call(
        self,
        model: str,
        messages: List[Dict[str, str]],
        max_tokens: int = 750,
        temperature: float = 0.5,
        reasoning_effort: Optional[str] = "low",
        timeout: float = 12.0
    ) -> Optional[str]:
        """Llamada rápida no-streaming a Groq (usada para Pasada 1 de Auto-Crítica Silenciosa)."""
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.groq_api_key}",
            "Content-Type": "application/json"
        }
        payload = self._build_groq_payload(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
            stream=False,
            reasoning_effort=reasoning_effort
        )
        r = self._http.post(url, headers=headers, json=payload, timeout=timeout)
        if r.status_code == 200:
            content = r.json().get("choices", [{}])[0].get("message", {}).get("content", "") or ""
            clean = re.sub(r'<think>[\s\S]*?</think>', '', content).strip()
            return clean if clean else None
        logger.warning(f"Groq single call error {r.status_code}: {r.text[:180]}")
        return None

    def _stream_groq_unified(
        self,
        user_prompt: str,
        user_turn_content: str,
        system_prompt: str,
        route: Dict[str, Any],
        is_plan: bool = False,
        is_friend: bool = False
    ):
        """
        Motor unificado de streaming sobre Groq LPU con:
          - Conexión persistente keep-alive (self._http)
          - Limpieza de bloques <think>
          - Auto-Crítica Silenciosa en 2 pasadas (Draft -> Auditor 120B -> Respuesta Final)
          - Extracción automática de [PASO X] y Auto-Memoria
        """
        if not self.is_hybrid_active():
            return

        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.groq_api_key}",
            "Content-Type": "application/json"
        }
        model = route["model"]
        badge = route["badge"]
        max_tokens = route.get("max_tokens", 500)
        temperature = route.get("temperature", 0.65)
        effort = route.get("reasoning_effort")
        use_critique = route.get("use_self_critique", False)

        recent_history = self.history[-4:] if len(self.history) > 4 else self.history
        messages = [{"role": "system", "content": system_prompt}]
        for turn in recent_history:
            messages.append(turn)
        messages.append({"role": "user", "content": user_turn_content})

        t_start = time.time()
        yield {"type": "meta", "brain": badge, "model": model}

        # --- AUTO-CRÍTICA SILENCIOSA EN 2 PASADAS (Draft -> Auditor 120B) ---
        stream_messages = messages
        stream_model = model
        stream_effort = effort
        fallback_draft: Optional[str] = None

        if use_critique:
            try:
                yield {
                    "type": "thought_token",
                    "content": "🔎 Auto-Crítica silenciosa: auditando borrador...",
                    "thought_text": "🔎 Pasada 1/2: generando borrador y verificando huecos lógicos, bugs y cero humo..."
                }
                draft = self._groq_single_call(
                    model=model,
                    messages=messages,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    reasoning_effort="low" if "gpt-oss" in model.lower() else None,
                    timeout=10.0
                )
                if draft:
                    fallback_draft = draft
                    yield {
                        "type": "thought_token",
                        "content": "⚡ Pasada 2/2: puliendo veredicto final...",
                        "thought_text": "⚡ Pasada 2/2: eliminando relleno y blindando respuesta definitiva..."
                    }
                    auditor_system = (
                        "Eres el Auditor Cognitivo Silencioso de F3NIX (Pasada 2 de verificación).\n"
                        "Recibirás la consulta original y un borrador de respuesta.\n"
                        "TU MISIÓN SILENCIOSA:\n"
                        "1. Detecta errores lógicos, bugs técnicos, contradicciones, puntos ciegos o 'chamuyo' genérico.\n"
                        "2. Preserva estrictamente el formato solicitado (ej. etiquetas [PASO X: ...] si es plan, o reglas constitucionales).\n"
                        "3. Mejora la precisión, concreción y utilidad práctica eliminando relleno.\n"
                        "4. REGLA ABSOLUTA: Emite ÚNICAMENTE la respuesta final ya corregida y lista para el usuario en español. "
                        "PROHIBIDO decir 'Aquí tienes la versión mejorada', 'He revisado el borrador' o mencionar el borrador."
                    )
                    auditor_user = (
                        f"[CONSULTA DEL USUARIO]:\n{user_turn_content}\n\n"
                        f"[BORRADOR A AUDITAR Y SUPERAR]:\n{draft}"
                    )
                    stream_messages = [
                        {"role": "system", "content": auditor_system},
                        {"role": "user", "content": auditor_user}
                    ]
                    stream_model = self.groq_models.get("deep", "openai/gpt-oss-120b")
                    stream_effort = "low"
                    self._log_activity("Auto-Crítica", f"{model} → {stream_model}", f"Borrador auditado en {time.time() - t_start:.2f}s")
            except Exception as crit_err:
                logger.warning(f"Auto-Crítica Pasada 1 omitida: {crit_err}")

        # --- STREAMING FINAL CON FAILOVER AUTOMÁTICO ANTE 429, VACÍO O FALSO RECHAZO ---
        # Si un modelo gpt-oss emite vacío o falso rechazo genérico, rota silenciosamente a Qwen 27B
        # (y si hace falta, chat_stream caerá a Ollama local) sin mostrar ni guardar el rechazo.
        groq_fallback_order = [stream_model]
        for alt in [
            self.groq_models.get("code", "qwen/qwen3.8-27b"),
            self.groq_models.get("fast", "openai/gpt-oss-20b"),
            self.groq_models.get("deep", "openai/gpt-oss-120b")
        ]:
            if alt and alt not in groq_fallback_order:
                groq_fallback_order.append(alt)

        clean_text = ""
        used_model = stream_model

        for attempt_model in groq_fallback_order:
            attempt_effort = stream_effort if attempt_model == stream_model else ("low" if "gpt-oss" in attempt_model.lower() else None)
            payload = self._build_groq_payload(
                model=attempt_model,
                messages=stream_messages,
                max_tokens=max_tokens,
                temperature=0.45 if use_critique else temperature,
                stream=True,
                reasoning_effort=attempt_effort
            )
            accumulated_text = ""
            attempt_clean = ""
            sentence_buffer = ""
            pending_buffer = ""
            flushed_initial = not ("gpt-oss" in attempt_model.lower())
            in_think = False
            got_200 = False

            try:
                with self._http.post(url, headers=headers, json=payload, stream=True, timeout=18.0) as r:
                    if r.status_code == 429:
                        logger.warning(f"Groq HTTP 429 en {attempt_model}; rotando automáticamente al siguiente modelo Groq...")
                        continue
                    if r.status_code == 200:
                        got_200 = True
                        used_model = attempt_model
                        for line in r.iter_lines():
                            if not line:
                                continue
                            line_str = line.decode("utf-8", errors="ignore")
                            if line_str.startswith("data: ") and line_str != "data: [DONE]":
                                try:
                                    data = json.loads(line_str[6:])
                                    delta = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                except Exception:
                                    continue
                                if not delta:
                                    continue

                                accumulated_text += delta
                                if "<think>" in delta:
                                    in_think = True
                                if in_think:
                                    if "</think>" in accumulated_text:
                                        in_think = False
                                        after = accumulated_text.split("</think>", 1)[1]
                                        if after:
                                            attempt_clean = after
                                            if flushed_initial:
                                                sentence_buffer = after
                                                yield {"type": "token", "content": after, "full_text": attempt_clean}
                                            else:
                                                pending_buffer = after
                                    continue

                                attempt_clean += delta

                                # En modelos gpt-oss retenemos los primeros ~65 chars (~80ms) para filtrar falsos rechazos
                                if not flushed_initial:
                                    pending_buffer += delta
                                    if len(pending_buffer) >= 65 and not self._is_generic_refusal(pending_buffer):
                                        flushed_initial = True
                                        sentence_buffer += pending_buffer
                                        yield {"type": "token", "content": pending_buffer, "full_text": attempt_clean}
                                        pending_buffer = ""
                                    continue

                                sentence_buffer += delta
                                yield {"type": "token", "content": delta, "full_text": attempt_clean}

                                m = re.search(r'([.!?\n])(\s+|$)', sentence_buffer)
                                if m and len(sentence_buffer.strip()) >= 15:
                                    idx = m.end()
                                    candidate = sentence_buffer[:idx].strip()
                                    if candidate:
                                        yield {"type": "sentence", "content": candidate}
                                    sentence_buffer = sentence_buffer[idx:]

                        # Revisar si la respuesta retenida o final es vacía o un rechazo genérico falso positivo
                        if not attempt_clean.strip() or self._is_generic_refusal(attempt_clean):
                            logger.warning(f"Groq ({attempt_model}) devolvió vacío o rechazo genérico ('{attempt_clean[:60]}'); reintentando con modelo alternativo...")
                            continue

                        if not flushed_initial and pending_buffer:
                            sentence_buffer += pending_buffer
                            yield {"type": "token", "content": pending_buffer, "full_text": attempt_clean}
                            pending_buffer = ""

                        if sentence_buffer.strip():
                            yield {"type": "sentence", "content": sentence_buffer.strip()}

                        clean_text = attempt_clean
                        break
                    else:
                        logger.warning(f"Groq HTTP {r.status_code} ({attempt_model}): {r.text[:200]}")
                        continue
            except Exception as e:
                logger.warning(f"Groq API falló o timeout ({attempt_model}): {e}")
                if got_200 and attempt_clean.strip() and not self._is_generic_refusal(attempt_clean):
                    clean_text = attempt_clean
                    break
                continue
        stream_model = used_model

        # Si Pasada 2 falló pero tenemos el borrador sano de Pasada 1, entregarlo
        final_clean = clean_text.strip()
        if (not final_clean or self._is_generic_refusal(final_clean)) and fallback_draft and not self._is_generic_refusal(fallback_draft):
            final_clean = fallback_draft
            yield {"type": "token", "content": final_clean, "full_text": final_clean}
            yield {"type": "sentence", "content": final_clean}

        if final_clean and not self._is_generic_refusal(final_clean):
            if is_plan and self.task_manager:
                step_matches = re.findall(r'\[PASO \d+:\s*([^\]]+)\]', final_clean, re.IGNORECASE)
                if step_matches:
                    self.task_manager.add_plan_steps(step_matches)
                    yield {"type": "plan_steps", "steps": step_matches}

            learned_fact = self.memory.auto_extract_facts(user_prompt)
            if learned_fact:
                self._log_activity("Memoria", "Auto-Memoria Aprendida", learned_fact)
                yield {"type": "auto_memory", "fact": learned_fact}

            self.history.append({"role": "user", "content": user_prompt})
            self.history.append({"role": "assistant", "content": final_clean})
            self._save_session()
            if not is_friend:
                InstantCache.put_cache(user_prompt, final_clean)
            if len(self.history) > self.max_history_turns * 2:
                self.history = self.history[-(self.max_history_turns * 2):]

            elapsed = time.time() - t_start
            cat = "Llamada" if is_friend else "Inferencia Híbrida"
            self._log_activity(cat, f"{badge} ({stream_model})", f"Completado en {elapsed:.2f}s ({len(final_clean)} chars)")

    def _stream_groq_friend(self, user_prompt: str, system_prompt: str):
        """Wrapper compatible para modo llamada/amigo sobre el router híbrido de 3 velocidades."""
        route = self.select_groq_route(user_prompt, is_friend=True)
        yield from self._stream_groq_unified(
            user_prompt=user_prompt,
            user_turn_content=user_prompt,
            system_prompt=system_prompt,
            route=route,
            is_plan=False,
            is_friend=True
        )

    def _quick_groq_or_local(self, system_prompt: str, user_content: str, max_tokens: int = 350, temperature: float = 0.3) -> Optional[str]:
        """Helper ultrarrápido (<500ms) con failover entre Qwen 27B / GPT-OSS 20B / 120B y fallback Ollama."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]
        if self.is_hybrid_active():
            for cand in [
                self.groq_models.get("code", "qwen/qwen3.8-27b"),
                self.groq_models.get("fast", "openai/gpt-oss-20b"),
                self.groq_models.get("deep", "openai/gpt-oss-120b")
            ]:
                try:
                    res = self._groq_single_call(
                        model=cand,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        reasoning_effort="low" if "gpt-oss" in cand.lower() else None,
                        timeout=8.0
                    )
                    if res and not self._is_generic_refusal(res):
                        return res
                except Exception:
                    continue
        # Fallback local en Ollama si estamos offline o Solo Local
        if self.is_server_online():
            try:
                payload = {
                    "model": self.current_model,
                    "messages": messages,
                    "stream": False,
                    "keep_alive": "60m",
                    "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": 1024}
                }
                r = self._http.post(f"{self.base_url}/api/chat", json=payload, timeout=30)
                if r.status_code == 200:
                    raw = r.json().get("message", {}).get("content", "")
                    clean = re.sub(r'<think>[\s\S]*?</think>', '', raw).strip()
                    if clean:
                        return clean
            except Exception as e:
                logger.warning(f"Fallback local falló en _quick_groq_or_local: {e}")
        return None

    def polish_dictated_text(self, raw_text: str) -> str:
        """
        Dictado Inteligente estilo Wispr Flow (Ctrl+Alt+D):
        Limpia muletillas, corrige ortografía/puntuación y soporta prefijos rápidos
        ('en inglés:', 'formal:', 'correo:').
        """
        clean_raw = (raw_text or "").strip()
        if not clean_raw:
            return ""

        lower = clean_raw.lower()
        if any(lower.startswith(p) for p in ["en inglés", "en ingles", "traduce al inglés", "traduce al ingles"]):
            body = re.sub(r'^(?:en\s+ingl[eé]s|traduce\s+al\s+ingl[eé]s)\s*[:,.-]?\s*', '', clean_raw, flags=re.IGNORECASE).strip()
            sys_p = (
                "Translate the dictated Spanish text into natural, fluent, well-punctuated English. "
                "Output ONLY the final translated text without quotes, labels, or explanations."
            )
            target = body or clean_raw
        elif any(lower.startswith(p) for p in ["formal", "correo", "email", "mail"]):
            body = re.sub(r'^(?:formal|correo|e?mail)\s*[:,.-]?\s*', '', clean_raw, flags=re.IGNORECASE).strip()
            sys_p = (
                "Reescribe el siguiente texto dictado por voz en español profesional, claro, cordial y bien puntuado, "
                "listo para enviar por correo o mensaje formal. Devuelve ÚNICAMENTE el texto final sin comillas ni preámbulos."
            )
            target = body or clean_raw
        else:
            sys_p = (
                "Eres un corrector invisible de dictado por voz en español.\n"
                "Limpia muletillas ('eh', 'este', 'emmm', 'o sea'), corrige puntuación, tildes y mayúsculas, "
                "manteniendo exactamente la intención, el tono y el contenido del hablante.\n"
                "REGLA ABSOLUTA: Devuelve ÚNICAMENTE el texto final corregido, sin comillas envolventes ni comentarios."
            )
            target = clean_raw

        polished = self._quick_groq_or_local(sys_p, target, max_tokens=320, temperature=0.2)
        if polished:
            polished = polished.strip().strip('"').strip("«»").strip()
            if polished:
                self._log_activity("Dictado Inteligente", "Texto pulido", polished[:60])
                return polished

        # Fallback seguro: capitalizar primera letra
        return clean_raw[0].upper() + clean_raw[1:] if len(clean_raw) > 1 else clean_raw.upper()

    def analyze_snipped_ocr(self, ocr_text: str, user_instruction: str = "") -> str:
        """
        Analiza en < 1.5s el texto extraído por OCR (winocr) de un recorte de pantalla (Ctrl+Alt+R).
        Detecta automáticamente si es código/error, texto en otro idioma, tabla o nota.
        """
        clean_ocr = (ocr_text or "").strip()
        if not clean_ocr:
            return "No se detectó texto legible en el área recortada."

        salutation = self.memory.get_salutation()
        instruction = (user_instruction or "").strip()
        sys_p = (
            f"Eres F3NIX, asistente de escritorio de {salutation}.\n"
            "El usuario recortó una región de su pantalla y se extrajo su texto con OCR.\n"
            "Responde en español, directo al grano y práctico:\n"
            "- Si ves un error o stacktrace de código: explica la causa raíz y da la solución exacta.\n"
            "- Si es texto en inglés u otro idioma: tradúcelo y resúmelo brevemente.\n"
            "- Si son datos, números o una tabla: extrae la conclusión clave.\n"
            "- Si el usuario agregó una instrucción específica, cúmplela prioritariamente."
        )
        user_msg = (
            f"[TEXTO RECORTADO DE PANTALLA (OCR)]:\n```\n{clean_ocr[:3500]}\n```\n"
            + (f"\n[INSTRUCCIÓN DEL USUARIO]: {instruction}" if instruction else "\nAnaliza, explica o resuelve lo que aparece en este recorte.")
        )
        ans = self._quick_groq_or_local(sys_p, user_msg, max_tokens=650, temperature=0.35)
        if ans:
            self._log_activity("Recorte IA (OCR)", "Análisis completado", f"{len(clean_ocr)} chars OCR -> {len(ans)} chars")
            return ans
        return f"Texto detectado en el recorte:\n{clean_ocr[:800]}"

    def summarize_call_session(self, call_turns: List[Dict[str, str]]) -> Dict[str, Any]:
        """
        Acta Automática al colgar la llamada:
        Genera un resumen ejecutivo, guarda las conclusiones clave en MemoryVault
        y agrega automáticamente las tareas/pendientes detectados a TaskManager.
        """
        user_turns = [t for t in (call_turns or []) if t.get("role") == "user" and t.get("text", "").strip()]
        if len(user_turns) < 2:
            return {"saved": False, "summary": "", "tasks_added": []}

        transcript_lines = []
        for t in call_turns[-20:]:
            who = "Usuario" if t.get("role") == "user" else "F3NIX"
            txt = (t.get("text") or "").strip()
            if txt:
                transcript_lines.append(f"{who}: {txt}")
        transcript = "\n".join(transcript_lines)[:3500]

        sys_p = (
            "Analiza la siguiente transcripción de una llamada telefónica con F3NIX y devuelve ÚNICAMENTE un JSON válido "
            "(sin bloques markdown) con este esquema exacto:\n"
            "{\"summary\": \"resumen de 1 a 2 frases con las decisiones o conclusiones clave\", "
            "\"tasks\": [\"tarea pendiente concreta 1\", \"tarea 2\"]}\n"
            "Si el usuario no mencionó pendientes accionables, devuelve \"tasks\": []."
        )
        raw_json = self._quick_groq_or_local(sys_p, transcript, max_tokens=320, temperature=0.2)
        summary_text = ""
        tasks_list: List[str] = []

        if raw_json:
            try:
                # Extraer primer objeto JSON válido si vino con texto extra
                m = re.search(r'\{[\s\S]*\}', raw_json)
                parsed = json.loads(m.group(0) if m else raw_json)
                summary_text = str(parsed.get("summary", "")).strip()
                raw_tasks = parsed.get("tasks", [])
                if isinstance(raw_tasks, list):
                    tasks_list = [str(x).strip() for x in raw_tasks if str(x).strip()][:5]
            except Exception as e:
                logger.warning(f"No se pudo parsear JSON de acta de llamada: {e}")
                summary_text = raw_json[:220].strip()

        if not summary_text:
            summary_text = f"Llamada de {len(user_turns)} turnos sobre: {user_turns[-1]['text'][:100]}"

        # Persistir en Bóveda de Memoria y TaskManager
        if self.memory:
            self.memory.add_fact(f"📞 Acta de llamada: {summary_text[:200]}")
        added_tasks = []
        if self.task_manager and tasks_list:
            for tk in tasks_list:
                self.task_manager.add_task(f"📞 {tk}")
                added_tasks.append(tk)

        self._log_activity("Acta de Llamada", "Resumen y tareas guardadas", f"{len(added_tasks)} tareas extraídas")
        return {
            "saved": True,
            "summary": summary_text,
            "tasks_added": added_tasks
        }

    def is_server_online(self, force_refresh: bool = False) -> bool:
        """Verifica si Ollama está en ejecución con caché de 15s y sesión HTTP persistente."""
        now = time.time()
        if not force_refresh and (now - self._ollama_online_ts) < 15.0:
            return self._ollama_online_val
        try:
            r = self._http.get(f"{self.base_url}/api/tags", timeout=2.0)
            self._ollama_online_val = (r.status_code == 200)
            self._ollama_online_ts = now
            if self._ollama_online_val:
                data = r.json()
                self._models_cache = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                self._models_cache_ts = now
            return self._ollama_online_val
        except Exception:
            self._ollama_online_val = False
            self._ollama_online_ts = now
            return False

    def list_installed_models(self, force_refresh: bool = False) -> List[str]:
        """Devuelve modelos instalados en Ollama usando caché de 60s para cero latencia en cada consulta."""
        now = time.time()
        if not force_refresh and self._models_cache and (now - self._models_cache_ts) < 60.0:
            return list(self._models_cache)
        try:
            r = self._http.get(f"{self.base_url}/api/tags", timeout=2.0)
            if r.status_code == 200:
                data = r.json()
                self._models_cache = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                self._models_cache_ts = now
                self._ollama_online_val = True
                self._ollama_online_ts = now
                return list(self._models_cache)
        except requests.exceptions.ConnectionError:
            logger.warning(f"Ollama no está en ejecución en {self.base_url}.")
        except Exception as e:
            logger.debug(f"Nota listando modelos de Ollama: {e}")
        return list(self._models_cache)

    def _ensure_valid_model(self):
        """Si el modelo por defecto no existe, busca una alternativa instalada dando prioridad a modelos rápidos."""
        installed = self.list_installed_models()
        if not installed:
            return
        
        names = [m.split(":")[0] for m in installed]
        if self.current_model not in installed and self.current_model not in names:
            fast_priority = ["llama3.2:3b", "llama3.2", "qwen2.5:3b", "hermes3", "llama"]
            for fp in fast_priority:
                for candidate in installed:
                    if fp in candidate.lower():
                        self.current_model = candidate
                        return
            self.current_model = installed[0]

    def set_model(self, model_name: str) -> bool:
        """Cambia el modelo activo dinámicamente."""
        self.current_model = model_name
        logger.info(f"Modelo de IA cambiado a: {model_name}")
        return True

    def select_optimal_model(self, prompt: str, is_turbo: bool = False, has_image: bool = False) -> tuple:
        """
        Smart Router Cerebral: Selecciona automáticamente el modelo óptimo instalado
        según el tipo de consulta para maximizar velocidad y precisión.
        Retorna: (model_name, brain_badge)
        """
        installed = self.list_installed_models()
        if not installed:
            return (self.current_model, "Predeterminado 🤖")

        # 1. Visión Multimodal (si hay imagen adjunta o solicitada)
        if has_image:
            for vm in ["moondream", "llava", "vision", "minicpm", "bakllava"]:
                for m in installed:
                    if vm in m.lower():
                        return (m, "Visión 👁️ (Moondream)")

        # 2. Modo Turbo forzado
        if is_turbo:
            for tb in ["llama3.2:3b", "llama3.2:1b", "qwen2.5:1.5b", "smollm2"]:
                for m in installed:
                    if tb in m.lower():
                        return (m, "Turbo ⚡")

        # 2b. Modo Charla con un Amigo (Prioriza modelos rápidos y conversacionales en español)
        if getattr(self, "friend_mode", False):
            for fm in ["llama3.2:3b", "llama3.2", "llama3.1", "qwen2.5:7b", "hermes3"]:
                for m in installed:
                    if fm in m.lower():
                        return (m, "Colega Amigo ☕")
            return (self.current_model, "Colega Amigo ☕")

        p_lower = prompt.lower()

        # 3. Modo Abogado del Diablo / Steelman Constitucional
        steelman_triggers = [
            "abogado del diablo", "cuestiona mi idea", "cuestiona este plan", "critica mi plan",
            "critica mi propuesta", "destruye mi propuesta", "destruye este plan", "puntos ciegos",
            "contraargumenta", "steelman", "criterio firme", "evalúa este dilema", "evalua este dilema"
        ]
        if any(w in p_lower for w in steelman_triggers):
            for dp in ["deepseek-r1", "phi4", "llama-3.1-8b", "hermes3"]:
                for m in installed:
                    if dp in m.lower():
                        return (m, "Abogado del Diablo ⚖️ (Steelman)")
            return (self.current_model, "Abogado del Diablo ⚖️")

        # 4. Modo Planificador Autónomo de Metas
        plan_triggers = [
            "planifica", "planificame", "planifícame", "crea un plan para", "diseña un plan para",
            "desglosa la meta", "desglosa este objetivo", "plan de acción para", "plan de accion para"
        ]
        if any(w in p_lower for w in plan_triggers):
            for pl in ["deepseek-r1", "phi4", "qwen2.5-coder", "llama3.2"]:
                for m in installed:
                    if pl in m.lower():
                        return (m, "Planificador Autónomo 🎯")
            return (self.current_model, "Planificador Autónomo 🎯")

        # 5. Código y Programación
        code_triggers = [
            "código", "codigo", "python", "flutter", "dart", "sql", "html", "css",
            "javascript", "typescript", "script", "función", "funcion", "error", "bug",
            "clase", "endpoint", "api", "refactoriza", "compila", "algoritmo", "git",
            "json", "yaml", "xml", "regex", "base de datos", "query", "postgres", "terminal", "powershell"
        ]
        if any(w in p_lower for w in code_triggers):
            for cd in ["qwen2.5-coder", "coder", "deepseek-coder"]:
                for m in installed:
                    if cd in m.lower():
                        return (m, "Código 💻 (Qwen Coder)")

        # 4. Razonamiento Profundo, Filosofía y Estrategia
        deep_triggers = [
            "analiza a fondo", "analizar a fondo", "filosofía", "filosofia", "estrategia",
            "por qué ocurre", "por que ocurre", "lógica", "logica", "demuestra",
            "debate", "dilema", "arquitectura", "explica detalladamente", "matemática",
            "matematica", "resuelve este problema", "paso a paso", "pros y contras"
        ]
        if any(w in p_lower for w in deep_triggers):
            for dp in ["deepseek-r1", "phi4", "llama-3.1-8b", "hermes3"]:
                for m in installed:
                    if dp in m.lower():
                        badge = "Razonamiento 🧠 (DeepSeek R1)" if "deepseek" in m.lower() else "Razonamiento 🧠 (Phi-4)"
                        return (m, badge)

        # 5. Por defecto: Modelo ágil estándar (Llama 3.2 3B o actual)
        for fg in ["llama3.2:3b", "llama3.2", "qwen2.5:3b"]:
            for m in installed:
                if fg in m.lower():
                    return (m, "Ágil ⚡ (Llama 3.2)")

        return (self.current_model, "Estándar ⚡")

    def clear_history(self):
        """Limpia el historial de conversación actual y documentos cargados."""
        self.history = []
        self.active_document = None
        self.active_document_name = None
        self._save_session()

    def load_document(self, filename: str, content: str):
        """Carga el contenido de un archivo arrastrado al asistente."""
        self.active_document_name = filename
        self.active_document = content
        logger.info(f"Documento cargado en F3nix: {filename} ({len(content)} caracteres)")

    def _log_activity(self, category: str, action: str, details: str = ""):
        """Emite eventos al registro de actividad en tiempo real del agente."""
        if self.on_activity_callback:
            try:
                self.on_activity_callback(category, action, details)
            except Exception as e:
                logger.error(f"Error emitiendo actividad del agente: {e}")

    def _check_system_tools(self, prompt: str) -> Optional[str]:
        """
        Intercepta comandos directos del sistema F3NIX (memoria, telemetría, hora, apps, temporizadores).
        """
        p_lower = prompt.lower().strip()

        # 0. Recordatorios Persistentes por Hora Exacta y Recurrentes ("acordame a las 18:30...", "todos los días a las 9...")
        if hasattr(self, "reminder_manager") and self.reminder_manager:
            if any(k in p_lower for k in ["qué recordatorios tengo", "que recordatorios tengo", "mis recordatorios", "lista de recordatorios", "ver recordatorios"]):
                self._log_activity("Recordatorios", "Consulta de Agenda", "Listado de recordatorios activos")
                return self.reminder_manager.format_list()

            if any(k in p_lower for k in ["borra todos los recordatorios", "elimina todos los recordatorios", "cancela todos los recordatorios"]):
                n_del = self.reminder_manager.clear_all_reminders()
                self._log_activity("Recordatorios", "Limpieza de Agenda", f"{n_del} eliminados")
                return f"Se eliminaron {n_del} recordatorios programados." if n_del else "No tenías recordatorios activos para borrar."

            cancel_m = re.search(r'(?:cancela|borra|elimina)\s+(?:el\s+)?recordatorio\s+(?:de\s+)?(.+)', p_lower)
            if cancel_m:
                kw = cancel_m.group(1).strip(" .!¡¿?")
                n_del = self.reminder_manager.cancel_matching(kw)
                if n_del:
                    self._log_activity("Recordatorios", "Cancelado", kw)
                    return f"Recordatorio relacionado con «{kw}» cancelado."

            parsed_rem = ReminderManager.parse_reminder_command(prompt)
            if parsed_rem:
                item = self.reminder_manager.add_reminder(
                    label=parsed_rem["label"],
                    hour=parsed_rem["hour"],
                    minute=parsed_rem["minute"],
                    tomorrow=parsed_rem["tomorrow"],
                    recurrence=parsed_rem["recurrence"]
                )
                rec_txt = " todos los días" if item["recurrence"] == "daily" else ""
                day_str = item["next_trigger_iso"][:10]
                self._log_activity("Recordatorios", f"{item['hour']:02d}:{item['minute']:02d}{rec_txt}", item["label"])
                return (
                    f"⏰ Recordatorio persistente guardado para las {item['hour']:02d}:{item['minute']:02d}{rec_txt} "
                    f"({day_str}): «{item['label']}». Sobrevive reinicios de Windows."
                )

        # 1. Comandos de Memoria Persistente (Hermes Vault)
        # 1a. Guardar nuevo recuerdo: "recuerda que...", "guarda en tu memoria que..."
        memory_prefixes = [
            "recuerda que ", "recuerda: ",
            "guarda en tu memoria que ", "guarda en memoria que ",
            "anota que ", "aprende que ", "toma nota de que "
        ]
        for pref in memory_prefixes:
            if p_lower.startswith(pref):
                fact_text = prompt[len(pref):].strip(" .!¡¿?")
                if fact_text:
                    self.memory.add_fact(fact_text)
                    self._log_activity("Memoria", "Nuevo Recuerdo Guardado", fact_text)
                    return f"Entendido, Fenix. He grabado en mi memoria permanente: «{fact_text}»."

        # 1b. Consultar memoria: "¿qué recuerdas sobre mí?", "¿cuál es tu memoria?"
        memory_query_triggers = [
            "qué recuerdas sobre mí", "que recuerdas sobre mi",
            "qué recuerdas", "que recuerdas",
            "cuál es tu memoria", "cual es tu memoria",
            "qué tienes en memoria", "que tienes en memoria",
            "enséñame tu memoria", "ensename tu memoria"
        ]
        if any(mq in p_lower for mq in memory_query_triggers):
            self._log_activity("Memoria", "Consulta de Memoria Vault", "Lectura de hechos y perfil")
            facts = self.memory.data.get("facts", [])
            user_name = self.memory.data.get("user_name", "Fenix")
            role = self.memory.data.get("role", "Desarrollador")
            if not facts:
                return f"Tengo registrado que tu nombre es {user_name} ({role}), pero aún no tengo recuerdos adicionales anotados."
            bullet_points = "\n".join([f"• [{f.get('date', '')}] {f.get('text')}" for f in facts[-8:]])
            return f"Esto es lo que tengo grabado en mi memoria persistente sobre ti ({user_name}):\n\n{bullet_points}"

        # 2. Telemetría de hardware
        telemetry_triggers = ["cómo está el sistema", "estado del sistema", "telemetría", "diagnóstico del sistema", "cómo está la pc", "uso de ram", "uso de cpu"]
        if any(t in p_lower for t in telemetry_triggers):
            self._log_activity("Sistema", "Lectura de Telemetría", "CPU, RAM y Discos")
            return F3nixTools.get_system_telemetry()

        # 3. Hora y fecha en tiempo real
        time_triggers = ["qué hora es", "qué hora tienes", "qué fecha es", "en qué día estamos", "dime la hora"]
        if any(t in p_lower for t in time_triggers):
            self._log_activity("Sistema", "Consulta Horaria", "Hora y Fecha actual")
            return F3nixTools.get_time_and_date()

        # 4. Temporizadores / Pomodoro por voz
        timer_match = re.search(r'(?:pomodoro|temporizador|avísame en|alarma de|cuenta regresiva de)\s*(?:de)?\s*(\d+(?:\.\d+)?)\s*(minutos?|min|segundos?|seg)?', p_lower)
        if timer_match:
            qty = float(timer_match.group(1))
            unit = timer_match.group(2) or "min"
            minutes = qty if "seg" not in unit else qty / 60.0

            label = "Pomodoro" if "pomodoro" in p_lower else "Alarma programada"
            callback = self.on_timer_finished_callback or (lambda l: None)
            self._log_activity("Herramientas", "Temporizador Creado", f"{label} para {minutes:.1f} min")
            return F3nixTools.start_timer(minutes, label, callback)

        # 5. Apertura de programas
        if p_lower.startswith("abre ") or p_lower.startswith("abrir ") or p_lower.startswith("inicia "):
            app_target = p_lower.replace("abre ", "").replace("abrir ", "").replace("inicia ", "").strip()
            self._log_activity("Herramientas", "Lanzamiento de App", app_target)
            return F3nixTools.open_application(app_target)

        # 5b. Piloto Automático: Sincronización con GitHub
        github_triggers = [
            "sube a github", "subir a github", "sube el código a github", "subir el código a github",
            "sube mi código a github", "sube los cambios a github", "sincroniza con github",
            "sincronizar con github", "haz git push", "git push", "actualiza el repositorio",
            "subir cambios a github"
        ]
        if any(gt in p_lower for gt in github_triggers):
            commit_msg = None
            msg_match = re.search(r'(?:con mensaje|mensaje|comentario)\s+["«\']?([^"»\']+)["«\']?', prompt, re.IGNORECASE)
            if msg_match:
                commit_msg = msg_match.group(1).strip()
            self._log_activity("Piloto Automático", "GitHub Sync", commit_msg or "Automático")
            return F3nixTools.sync_github(commit_message=commit_msg)

        # 5c. Piloto Automático: Crear carpetas en el escritorio
        folder_triggers = [
            "crea una carpeta en el escritorio llamada", "crear una carpeta en el escritorio llamada",
            "crea una carpeta en el escritorio", "crear carpeta en el escritorio",
            "crea una carpeta llamada", "crear una carpeta llamada"
        ]
        for ft in folder_triggers:
            if ft in p_lower:
                idx = p_lower.find(ft)
                folder_name = prompt[idx + len(ft):].strip(" :,-'\"«»")
                if not folder_name:
                    folder_name = "Nueva_Carpeta_F3NIX"
                self._log_activity("Piloto Automático", "Crear Carpeta", folder_name)
                return F3nixTools.create_desktop_folder(folder_name)

        # 6. Crear notas en el escritorio de Windows
        note_triggers = [
            "crea una nota en el escritorio", "crear nota en el escritorio",
            "anota en el escritorio", "guarda una nota en el escritorio",
            "nota en el escritorio", "crear una nota con", "crea una nota con"
        ]
        for nt in note_triggers:
            if nt in p_lower:
                idx = p_lower.find(nt)
                remainder = prompt[idx + len(nt):].strip(" :,-")
                if remainder.lower().startswith("con "):
                    remainder = remainder[4:].strip()
                title = "Nota_F3NIX"
                m_title = re.search(r'(?:titulada|llamada)\s+([^\s,]+)', remainder, re.IGNORECASE)
                if m_title:
                    title = m_title.group(1)
                self._log_activity("Sistema", "Nota en Escritorio", title)
                return F3nixTools.create_desktop_note(title=title, content=remainder or "Nota creada por F3NIX")

        # 7. Espacio en disco y almacenamiento
        disk_triggers = [
            "espacio libre", "espacio en disco", "espacio en el disco", "cuánto espacio",
            "cuanto espacio", "almacenamiento libre", "disco d", "disco c", "estado de discos"
        ]
        if any(dt in p_lower for dt in disk_triggers) and ("disco" in p_lower or "espacio" in p_lower or "almacenamiento" in p_lower or "gigas" in p_lower):
            drive = None
            if "disco d" in p_lower or "en d" in p_lower:
                drive = "D"
            elif "disco c" in p_lower or "en c" in p_lower:
                drive = "C"
            self._log_activity("Sistema", "Lectura de Discos", drive or "Todos")
            return F3nixTools.get_disk_space_info(drive)

        # 8. Cierre de programas
        close_triggers = ["cierra ", "cerrar ", "termina ", "finaliza "]
        for ct in close_triggers:
            if p_lower.startswith(ct):
                app_target = p_lower[len(ct):].strip(" .!")
                self._log_activity("Sistema", "Cierre de App", app_target)
                return F3nixTools.close_application(app_target)

        # 9. Control de volumen de audio
        volume_triggers = [
            "silencia el volumen", "silencia el audio", "mutea", "mutear",
            "sube el volumen", "subir volumen", "baja el volumen", "bajar volumen",
            "volumen al máximo", "silenciar volumen", "silenciar audio"
        ]
        if any(vt in p_lower for vt in volume_triggers) or ("volumen" in p_lower and ("sub" in p_lower or "baj" in p_lower or "mute" in p_lower or "silenci" in p_lower)):
            self._log_activity("Sistema", "Control de Volumen", prompt)
            return F3nixTools.set_system_volume(prompt)

        # 10. Búsqueda y apertura rápida de archivos locales ("busca el archivo...", "abre el archivo...")
        search_file_triggers = [
            "busca el archivo", "buscar el archivo", "busca en mis archivos", "dónde está el archivo",
            "donde esta el archivo", "dónde guardé el archivo", "donde guarde el archivo",
            "dónde guardé", "donde guarde", "encuentra el archivo", "localiza el archivo"
        ]
        open_file_triggers = ["abre el archivo", "abrir el archivo", "abre el documento", "abrir el documento"]

        is_open_file = any(p_lower.startswith(oft) for oft in open_file_triggers)
        is_search_file = any(sft in p_lower for sft in search_file_triggers)

        if is_open_file or is_search_file:
            from core.file_searcher import FileSearcher
            fs = FileSearcher()
            target_query = p_lower
            for trg in (open_file_triggers if is_open_file else search_file_triggers):
                if trg in target_query:
                    target_query = target_query.replace(trg, "")
            target_query = target_query.strip(" :.-¿?¡!")
            if not target_query:
                target_query = prompt.strip()

            self._log_activity("Archivos", "Búsqueda Local", target_query)
            results = fs.search(target_query, max_results=3)

            if not results:
                return f"No encontré ningún archivo que coincida con «{target_query}» en tus rutas principales de Windows."

            if is_open_file:
                top = results[0]
                opened = FileSearcher.open_file(top["path"])
                if opened:
                    return f"He abierto el archivo «{top['name']}» en tu pantalla, Fenix."
                else:
                    FileSearcher.reveal_in_explorer(top["path"])
                    return f"He abierto la carpeta contenedora de «{top['name']}» en el Explorador de Windows."

            lines = [f"He encontrado los siguientes archivos para «{target_query}» en tu sistema:"]
            for r in results:
                size_str = f"({r['size_kb']} KB)" if not r["is_dir"] else "(Carpeta)"
                lines.append(f"• {r['name']} {size_str} — {r['path']}")
            lines.append("\nPuedes decir 'abre el archivo [nombre]' para abrirlo de inmediato.")
            return "\n".join(lines)

        # 11. Briefing Ejecutivo del Día ("Dame mi reporte", "Reporte de comandante")
        briefing_triggers = [
            "dame mi reporte", "reporte del día", "reporte del dia", "briefing del día", "briefing del dia",
            "briefing", "buenos días fenix", "buenos dias fenix", "cómo pinta el día", "como pinta el dia",
            "resumen del día", "resumen del dia", "reporte de comandante"
        ]
        if any(bt in p_lower for bt in briefing_triggers):
            self._log_activity("Sistema", "Briefing Ejecutivo", "Compilación de telemetría y metas")
            return F3nixTools.generate_executive_briefing(
                user_name=self.memory.get_user_name(),
                salutation=self.memory.get_salutation(),
                task_manager=self.task_manager
            )

        # 12. Rutinas y Macros por Voz ("Modo programación", "Modo enfoque", "Cierra mi jornada")
        routine_triggers = [
            "modo programación", "modo programacion", "modo desarrollo", "modo trabajo", "modo código", "modo codigo",
            "modo enfoque", "modo concentración", "modo concentracion", "modo estudio", "modo zen",
            "cierra mi jornada", "cerrar jornada", "fin de jornada", "terminar jornada", "cierra la jornada", "fin del día", "fin del dia"
        ]
        for rt in routine_triggers:
            if rt in p_lower:
                self._log_activity("Rutinas", "Ejecución de Macro", rt)
                def _on_turbo_toggle(val: bool):
                    self.turbo_mode = val
                return F3nixTools.execute_routine(
                    routine_name=rt,
                    user_name=self.memory.get_user_name(),
                    timer_callback=self.on_timer_finished_callback,
                    turbo_callback=_on_turbo_toggle,
                    task_manager=self.task_manager
                )

        # 13. Historial inteligente de portapapeles y recuperación
        clipboard_history_triggers = [
            "historial de portapapeles", "historial del portapapeles", "qué copié antes", "que copie antes",
            "qué tengo copiado", "que tengo copiado", "últimas cosas que copié", "ultimas cosas que copie",
            "recupera lo que copié", "recupera lo que copie", "qué copié", "que copie"
        ]
        if any(cht in p_lower for cht in clipboard_history_triggers):
            self._log_activity("Portapapeles", "Historial de Copiado", "Consulta de ClipboardRing")
            return F3nixTools.clipboard_ring.format_history_summary(limit=5)

        restore_clip_match = re.search(r'(?:copia|pega|restaura)\s+(?:el\s+)?(?:número|numero|item|texto)\s*(\d+)', p_lower)
        if restore_clip_match:
            idx = int(restore_clip_match.group(1))
            val = F3nixTools.clipboard_ring.get_item(idx)
            if val:
                try:
                    from PyQt6.QtWidgets import QApplication
                    app = QApplication.instance()
                    if app:
                        app.clipboard().setText(val)
                except Exception:
                    pass
                self._log_activity("Portapapeles", "Restauración de Elemento", f"Item #{idx}")
                return f"Elemento #{idx} restaurado en tu portapapeles:\n«{val[:80]}...»\nPuedes pegarlo con Ctrl+V."
            else:
                return f"No encontré el elemento #{idx} en tu historial reciente del portapapeles."

        # 14. Detección instantánea de ventana activa en primer plano (<0.1ms)
        window_triggers = [
            "qué ventana tengo abierta", "que ventana tengo abierta", "qué programa estoy usando",
            "que programa estoy usando", "dónde estoy", "donde estoy", "qué tengo abierto", "que tengo abierto"
        ]
        if any(wt in p_lower for wt in window_triggers):
            win = F3nixTools.get_active_window_info()
            self._log_activity("Sistema", "Ventana Activa", win['app_name'])
            return f"Estás en {win['app_name']} con la ventana «{win['title']}»."

        # 15. Consulta de sesión previa / Continuidad de conversación
        session_query_triggers = [
            "qué estábamos hablando", "que estabamos hablando",
            "de qué hablábamos", "de que hablabamos",
            "de qué estábamos hablando", "de que estabamos hablando",
            "en qué nos quedamos", "en que nos quedamos",
            "recuérdame la charla", "recuerdame la charla",
            "último tema", "ultimo tema"
        ]
        if any(sq in p_lower for sq in session_query_triggers):
            if not self.history:
                return "Aún no tenemos una conversación previa registrada en esta sesión, Comandante."
            recent = self.history[-4:]
            summary_lines = []
            for h in recent:
                speaker = "Tú dijiste" if h["role"] == "user" else "F3NIX respondió"
                content_snip = h["content"][:100] + ("..." if len(h["content"]) > 100 else "")
                summary_lines.append(f"• {speaker}: «{content_snip}»")
            self._log_activity("Memoria", "Consulta de Sesión", "Historial recuperado")
            return "Esto es de lo último que estábamos hablando antes:\n\n" + "\n".join(summary_lines)

        return None

    def chat(
        self,
        user_prompt: str,
        clipboard_text: Optional[str] = None,
        force_web_search: bool = False,
        turbo: Optional[bool] = None
    ) -> str:
        """
        Procesa la consulta del usuario garantizando no-solapamiento de inferencias en CPU.
        """
        if not self._chat_lock.acquire(blocking=False):
            return "Estoy procesando tu solicitud anterior. Por favor espera un momento..."
        try:
            return self._execute_chat(user_prompt, clipboard_text, force_web_search, turbo)
        finally:
            if self._chat_lock.locked():
                self._chat_lock.release()

    def chat_stream(
        self,
        user_prompt: str,
        clipboard_text: Optional[str] = None,
        force_web_search: bool = False,
        turbo: Optional[bool] = None,
        image_base64: Optional[str] = None
    ):
        """
        Generador en streaming (frase a frase y token a token) para inferencia instantánea.
        Emite:
          - {"type": "meta", "brain": str, "model": str}
          - {"type": "token", "content": str, "full_text": str}
          - {"type": "sentence", "content": str}
          - {"type": "error", "content": str}
        """
        if not self._chat_lock.acquire(blocking=False):
            yield {"type": "error", "content": "Estoy procesando tu solicitud anterior. Por favor espera un momento..."}
            return

        try:
            is_turbo = self.turbo_mode if turbo is None else bool(turbo)
            p_clean = user_prompt.lower()

            # 1. Herramientas directas de sistema y memoria
            tool_reply = self._check_system_tools(user_prompt)
            if tool_reply:
                yield {"type": "meta", "brain": "Sistema ⚙️", "model": "Windows Tools"}
                yield {"type": "token", "content": tool_reply, "full_text": tool_reply}
                yield {"type": "sentence", "content": tool_reply}
                self.history.append({"role": "user", "content": user_prompt})
                self.history.append({"role": "assistant", "content": tool_reply})
                self._save_session()
                return

            # 1b. Caché Instantáneo (< 1ms) para saludos, cortesías o consultas repetidas
            if not image_base64:
                user_name = self.memory.get_user_name()
                salutation = self.memory.get_salutation()
                if getattr(self, "friend_mode", False):
                    tone = getattr(self, "call_tone", "amigo")
                    instant_reply = InstantCache.get_instant_friend_reply(user_prompt, user_name, salutation, tone=tone)
                    if instant_reply:
                        yield {"type": "meta", "brain": "Colega Amigo ☕", "model": "Caché Inmediato <1ms"}
                        yield {"type": "token", "content": instant_reply, "full_text": instant_reply}
                        yield {"type": "sentence", "content": instant_reply}
                        self.history.append({"role": "user", "content": user_prompt})
                        self.history.append({"role": "assistant", "content": instant_reply})
                        self._save_session()
                        return
                else:
                    instant_reply = InstantCache.get_instant_reply(user_prompt, user_name, salutation)
                    if instant_reply:
                        yield {"type": "meta", "brain": "Instantáneo ⚡", "model": "Caché <1ms"}
                        yield {"type": "token", "content": instant_reply, "full_text": instant_reply}
                        yield {"type": "sentence", "content": instant_reply}
                        self.history.append({"role": "user", "content": user_prompt})
                        self.history.append({"role": "assistant", "content": instant_reply})
                        self._save_session()
                        return

            # 2. Visión Multimodal ("mira mi pantalla", etc.)
            vision_triggers = [
                "mira mi pantalla", "qué ves en mi pantalla", "que ves en mi pantalla",
                "analiza mi pantalla", "mira la pantalla", "captura de pantalla",
                "qué hay en mi pantalla", "que hay en mi pantalla",
                "qué ves aquí", "que ves aqui", "lee mi pantalla", "mira esto"
            ]
            needs_vision = bool(image_base64) or (
                any(vt in p_clean for vt in vision_triggers) and
                ("pantalla" in p_clean or "ves" in p_clean or "captura" in p_clean or "esto" in p_clean)
            )

            if needs_vision:
                base64_img = image_base64
                if not base64_img:
                    self._log_activity("Visión", "Captura de Pantalla", "Capturando interfaz en vivo...")
                    screen_data = F3nixTools.capture_screen()
                    if not screen_data.get("success"):
                        err_msg = f"No se pudo capturar la pantalla: {screen_data.get('error')}"
                        yield {"type": "error", "content": err_msg}
                        return
                    base64_img = screen_data.get("base64")

                vision_model, brain_badge = self.select_optimal_model(user_prompt, is_turbo=is_turbo, has_image=True)
                yield {"type": "meta", "brain": brain_badge, "model": vision_model}

                if "Visión" not in brain_badge:
                    no_vision_msg = (
                        "He capturado tu pantalla, pero no tienes un modelo de visión activo en Ollama.\n"
                        "💡 Ejecuta en tu terminal: 'ollama pull moondream' para habilitar visión instantánea."
                    )
                    yield {"type": "token", "content": no_vision_msg, "full_text": no_vision_msg}
                    yield {"type": "sentence", "content": no_vision_msg}
                    return

                self._log_activity("Visión", f"Inferencia Multimodal ({vision_model})", "Analizando imagen de pantalla...")
                
                # Moondream comprende mejor las instrucciones en inglés
                vision_prompt = "Describe in detail what is visible on this computer screen. Mention any open applications, windows, websites, desktop icons, text, code, or errors."
                if "error" in user_prompt.lower() or "fallo" in user_prompt.lower():
                    vision_prompt = "Look at this computer screen. Specifically focus on any error messages, warning dialogs, logs, or debugging information."

                payload_vision = {
                    "model": vision_model,
                    "messages": [
                        {
                            "role": "user",
                            "content": vision_prompt,
                            "images": [base64_img]
                        }
                    ],
                    "stream": False,
                    "options": {"temperature": 0.2, "num_predict": 250}
                }

                raw_vision_desc = ""
                try:
                    res_v = requests.post(f"{self.base_url}/api/chat", json=payload_vision, timeout=45)
                    if res_v.status_code == 200:
                        raw_vision_desc = res_v.json().get("message", {}).get("content", "").strip()
                    else:
                        err = f"Error en inferencia de visión ({res_v.status_code}): {res_v.text}"
                        yield {"type": "error", "content": err}
                        return
                except Exception as e:
                    yield {"type": "error", "content": f"Error comunicando con modelo de visión: {e}"}
                    return

                if not raw_vision_desc:
                    raw_vision_desc = "A computer screen with open windows."

                # Sintetizar y traducir al español con Llama 3.2 para que F3NIX hable en español perfecto
                self._log_activity("Visión", "Síntesis en Español", "Traduciendo y explicando en español...")
                salutation = self.memory.get_salutation()
                synth_system_prompt = (
                    f"Eres F3NIX, el asistente de escritorio de IA de {salutation}.\n"
                    "DIRECTIVAS:\n"
                    "1. Responde SIEMPRE en español de forma natural, ágil y directa.\n"
                    "2. Explica claramente lo que el usuario tiene en pantalla basándote en la descripción visual proporcionada.\n"
                    "3. Sé conciso y útil (2 a 3 oraciones). NUNCA respondas en inglés."
                )

                synth_user_prompt = (
                    f"El usuario preguntó: «{user_prompt}».\n"
                    f"[Descripción visual detectada en la pantalla]:\n{raw_vision_desc}\n\n"
                    "Explícale en español qué tiene abierto y qué se observa en su pantalla."
                )

                payload_synth = {
                    "model": "llama3.2:3b",
                    "messages": [
                        {"role": "system", "content": synth_system_prompt},
                        {"role": "user", "content": synth_user_prompt}
                    ],
                    "stream": True,
                    "options": {"temperature": 0.5, "num_predict": 250, "repeat_penalty": 1.1}
                }

                accumulated = ""
                sent_buf = ""
                try:
                    with requests.post(f"{self.base_url}/api/chat", json=payload_synth, stream=True, timeout=60) as r:
                        if r.status_code == 200:
                            for line in r.iter_lines():
                                if not line:
                                    continue
                                chunk = json.loads(line.decode("utf-8"))
                                token = chunk.get("message", {}).get("content", "")
                                if token:
                                    accumulated += token
                                    sent_buf += token
                                    yield {"type": "token", "content": token, "full_text": accumulated}

                                    m = re.search(r'([.!?\n])(\s+|$)', sent_buf)
                                    if m and len(sent_buf.strip()) >= 15:
                                        idx = m.end()
                                        s_text = sent_buf[:idx].strip()
                                        if s_text:
                                            yield {"type": "sentence", "content": s_text}
                                        sent_buf = sent_buf[idx:]

                            if sent_buf.strip():
                                yield {"type": "sentence", "content": sent_buf.strip()}

                            self.history.append({"role": "user", "content": f"[Captura de Pantalla]: {user_prompt}"})
                            self.history.append({"role": "assistant", "content": accumulated.strip()})
                            return
                        else:
                            yield {"type": "sentence", "content": "No pude sintetizar la explicación de tu pantalla."}
                            return
                except Exception as e:
                    yield {"type": "error", "content": f"Error sintetizando visión en español: {e}"}
                    return

            # 3. Búsqueda Web
            search_triggers = [
                "busca en internet", "buscar en internet", "busca en la web", "buscar en la web",
                "noticias de", "precio de", "cotización de", "cotizacion de", "quién ganó", "quien gano",
                "quién es", "quien es", "dólar hoy", "dolar hoy", "clima hoy", "resultado de",
                "partido de hoy", "noticias hoy", "novedades de"
            ]
            needs_web_search = force_web_search or any(st in p_clean for st in search_triggers)
            web_context = ""
            if needs_web_search:
                clean_query = user_prompt
                for st in search_triggers:
                    clean_query = clean_query.replace(st, "")
                clean_query = clean_query.strip(" :¿?.,") or user_prompt
                import datetime
                today_str = datetime.datetime.now().strftime("%d/%m/%Y")
                self._log_activity("Búsqueda Web", "DuckDuckGo Live Search", clean_query)
                search_results = F3nixTools.search_web(clean_query)
                web_context = f"\n[DATOS DE INTERNET ({today_str})]:\n{search_results}\n"

            # 4. Contexto de documentos y portapapeles
            doc_context = ""
            if self.active_document:
                doc_context = f"\n[DOCUMENTO ADJUNTO: {self.active_document_name}]:\n{self.active_document[:2500]}\n"

            rag_context = ""
            if self.rag and self.rag.has_index():
                rag_snippets = self.rag.format_rag_context(user_prompt)
                if rag_snippets:
                    rag_context = f"\n{rag_snippets}\n"

            clip_context = ""
            if clipboard_text and len(clipboard_text.strip()) > 3:
                clip_triggers = [
                    "portapapeles", "copiado", "copié", "copie", "este texto",
                    "este código", "este codigo", "analiza esto", "revisa esto",
                    "explica esto", "corrige esto", "pegué", "pegue", "lo copiado"
                ]
                # Solo inyectar portapapeles cuando el usuario lo pide explícitamente (evita contaminar charlas)
                if any(ct in p_clean for ct in clip_triggers):
                    clip_context = f"\n[CONTENIDO DEL PORTAPAPELES]:\n{clipboard_text.strip()[:1500]}\n"

            # 5. Memoria en 2 Capas
            memory_triggers = [
                "recuerda", "acuerda", "sabes de mi", "sabes de mí", "quién soy", "quien soy",
                "mi proyecto", "mis proyectos", "mis metas", "mi vida", "consejo", "decisión",
                "decision", "opinas", "ayúdame a elegir", "ayudame a elegir", "plan", "rutina",
                "familia", "hijo", "entrenamiento", "finanzas", "bóveda", "boveda"
            ]
            needs_deep_memory = any(mt in p_clean for mt in memory_triggers)
            salutation = self.memory.get_salutation()
            if needs_deep_memory:
                memory_block = self.memory.get_memory_context()
            else:
                user_name = self.memory.get_user_name()
                tone = self.memory.data.get("tone_preference", "Directo, conciso y amigable")
                memory_block = f"[IDENTIDAD]:\n• Usuario: {user_name} ({salutation}) | Tono: {tone}"

            # 6. Detección de Modo Abogado del Diablo (Steelman) y Modo Planificador Autónomo
            steelman_triggers = [
                "abogado del diablo", "cuestiona mi idea", "cuestiona este plan", "critica mi plan",
                "critica mi propuesta", "destruye mi propuesta", "destruye este plan", "puntos ciegos",
                "contraargumenta", "steelman", "criterio firme", "evalúa este dilema", "evalua este dilema"
            ]
            is_steelman = any(st in p_clean for st in steelman_triggers)

            plan_triggers = [
                "planifica", "planificame", "planifícame", "crea un plan para", "diseña un plan para",
                "desglosa la meta", "desglosa este objetivo", "plan de acción para", "plan de accion para"
            ]
            is_plan = any(pt in p_clean for pt in plan_triggers)

            # Conciencia de ventana activa en primer plano (<0.1ms, zero-latency)
            win_info = F3nixTools.get_active_window_info()
            desktop_context = ""
            if win_info.get("app_name") not in ["Explorador de Windows", "Ventana de Windows"]:
                desktop_context = f"\n[VENTANA ACTIVA]: {win_info['app_name']} - «{win_info['title'][:60]}»\n"

            current_extras = f"{rag_context}{web_context}{doc_context}{clip_context}{desktop_context}"
            has_external_context = bool(web_context.strip() or doc_context.strip() or rag_context.strip())
            is_friend = getattr(self, "friend_mode", False)

            # RAG Constitucional Selectivo: inyecta dinámicamente módulos vivos y casos reales relevantes
            const_block = ""
            if is_steelman or self.reasoning.should_inject_constitution(user_prompt):
                const_block = self.reasoning.retrieve_relevant_constitution(user_prompt, max_modules=2, max_chars=1300)
                if const_block:
                    matched_names = self.reasoning.match_constitutional_modules(user_prompt, max_modules=2)
                    self._log_activity("Constitución", f"RAG Activado ({', '.join(matched_names) or 'casos'})", user_prompt[:55])

            if is_friend:
                system_prompt = self._build_call_personality_prompt(salutation, memory_block)
                if const_block and getattr(self, "call_tone", "amigo") == "director":
                    system_prompt += f"\n\n[CONSTITUCIÓN ACTIVA]:\n{const_block}"
                tone_label = getattr(self, "call_tone", "amigo").upper()
                user_turn_content = f"{current_extras}[LLAMADA VOZ A VOZ ({tone_label})]:\n{user_prompt}" if current_extras.strip() else user_prompt
            elif is_steelman:
                system_prompt = self.reasoning.build_director_system_prompt(salutation, topic=user_prompt)
                user_turn_content = self.reasoning.build_deliberation_prompt(user_prompt, salutation, context=current_extras)
            elif is_plan:
                system_prompt = (
                    f"Eres el Agente Planificador Autónomo F3NIX de {salutation}.\n"
                    "Tu misión es descomponer cualquier meta, objetivo o proyecto en exactamente 3 a 5 pasos secuenciales y accionables.\n"
                    "REGLAS DE FORMATO OBLIGATORIAS:\n"
                    "1. Cada paso debe comenzar estrictamente con el patrón: [PASO X: Título concreto de la tarea]\n"
                    "2. Debajo de cada etiqueta, explica en 1 a 2 oraciones qué debe ejecutarse.\n"
                    "3. Concluye con un resumen motivador indicando por qué paso comenzar hoy.\n"
                    f"{memory_block}"
                )
                if const_block:
                    system_prompt += f"\n\n[CONSTITUCIÓN MENTAL APLICABLE]:\n{const_block}"
                user_turn_content = f"{current_extras}[META A PLANIFICAR]:\n{user_prompt}" if current_extras.strip() else user_prompt
            else:
                system_prompt = (
                    f"Eres F3NIX, el asistente de escritorio de IA para Windows 11 de {salutation}.\n"
                    "DIRECTIVAS FUNDAMENTALES:\n"
                    "1. Responde SIEMPRE en español de forma natural, ágil y profesional.\n"
                    "2. CONCISIÓN: Para saludos ('hola', 'qué tal') o charlas informales, responde de forma breve y amigable (1 a 2 oraciones).\n"
                    "3. PRECISIÓN: Si te solicitan explicaciones técnicas, código o planes, sé claro, estructurado y directo al grano.\n\n"
                    f"{memory_block}"
                )
                if const_block:
                    system_prompt += f"\n\n=== PRINCIPIOS CONSTITUCIONALES ACTIVADOS PARA ESTA CONSULTA ===\n{const_block}"
                user_turn_content = f"{current_extras}[CONSULTA]:\n{user_prompt}" if current_extras.strip() else user_prompt

            # --- MOTOR HÍBRIDO DE 3 VELOCIDADES (Groq LPU sub-segundo + Auto-Crítica Silenciosa) ---
            if self.is_hybrid_active():
                route = self.select_groq_route(
                    user_prompt,
                    is_friend=is_friend,
                    is_steelman=is_steelman,
                    is_plan=is_plan,
                    has_external_context=has_external_context,
                    is_turbo=is_turbo
                )
                groq_produced_tokens = False
                for chunk in self._stream_groq_unified(
                    user_prompt=user_prompt,
                    user_turn_content=user_turn_content,
                    system_prompt=system_prompt,
                    route=route,
                    is_plan=is_plan,
                    is_friend=is_friend
                ):
                    if chunk.get("type") == "token":
                        groq_produced_tokens = True
                    yield chunk
                if groq_produced_tokens:
                    return
                logger.info("Groq no devolvió respuesta; ejecutando fallback transparente a Ollama local.")

            if not self.is_server_online():
                err = "Error: No se pudo conectar con Ollama (y Groq no respondió). Asegúrate de que Ollama esté iniciado."
                yield {"type": "error", "content": err}
                return

            # Smart Router Local (Ollama)
            model_to_use, brain_badge = self.select_optimal_model(user_prompt, is_turbo=is_turbo, has_image=False)
            yield {"type": "meta", "brain": brain_badge, "model": model_to_use}

            is_deep_request = "Razonamiento" in brain_badge or "Código" in brain_badge or is_steelman

            if getattr(self, "friend_mode", False):
                num_tokens = 60
                ctx_size = 512
            elif is_turbo:
                num_tokens = 90
                ctx_size = 1024
            elif is_steelman:
                num_tokens = 550
                ctx_size = 2048
            elif is_plan:
                num_tokens = 450
                ctx_size = 2048
            elif has_external_context:
                num_tokens = 600
                ctx_size = 2048
            elif is_deep_request:
                num_tokens = 400
                ctx_size = 2048
            else:
                num_tokens = 130
                ctx_size = 1536

            # Optimización de CPU para Intel Core i5 (4 núcleos físicos, num_ctx acotado y keep_alive 60m)
            options = {
                "temperature": 0.8 if getattr(self, "friend_mode", False) else (0.4 if is_turbo else 0.7),
                "num_predict": num_tokens,
                "repeat_penalty": 1.15 if getattr(self, "friend_mode", False) else 1.1,
                "num_thread": 4,
                "num_ctx": ctx_size,
                "top_k": 30
            }

            self._log_activity("Inferencia", f"Cerebro {model_to_use} ({brain_badge})", "Generando en streaming...")

            # Ventana deslizante para CPU: solo los últimos 4 turnos históricos para evitar sobrecarga en prefill
            recent_history = self.history[-4:] if len(self.history) > 4 else self.history
            messages = [{"role": "system", "content": system_prompt}]
            for turn in recent_history:
                messages.append(turn)
            messages.append({"role": "user", "content": user_turn_content})

            payload = {
                "model": model_to_use,
                "messages": messages,
                "stream": True,
                "keep_alive": "60m",
                "options": options
            }

            accumulated_text = ""
            accumulated_thought = ""
            clean_text = ""
            sentence_buffer = ""
            is_thinking = False

            try:
                with self._http.post(f"{self.base_url}/api/chat", json=payload, stream=True, timeout=90) as response:
                    if response.status_code == 200:
                        for line in response.iter_lines():
                            if not line:
                                continue
                            chunk = json.loads(line.decode("utf-8"))
                            token = chunk.get("message", {}).get("content", "")
                            if not token:
                                continue

                            accumulated_text += token

                            # Detección de inicio de bloque de pensamiento <think>
                            if "<think>" in token or ("<think>" in accumulated_text and not is_thinking and "</think>" not in accumulated_text):
                                is_thinking = True

                            if is_thinking:
                                accumulated_thought += token
                                if "</think>" in accumulated_thought or "</think>" in token:
                                    is_thinking = False
                                    parts = accumulated_thought.split("</think>", 1)
                                    pure_thought = parts[0].replace("<think>", "").strip()
                                    after_thought = parts[1] if len(parts) > 1 else ""
                                    yield {"type": "thought", "content": pure_thought, "status": "completed"}
                                    if after_thought:
                                        clean_text += after_thought
                                        sentence_buffer += after_thought
                                        yield {"type": "token", "content": after_thought, "full_text": clean_text}
                                else:
                                    clean_chunk = token.replace("<think>", "")
                                    if clean_chunk:
                                        yield {
                                            "type": "thought_token",
                                            "content": clean_chunk,
                                            "thought_text": accumulated_thought.replace("<think>", "").strip()
                                        }
                                continue

                            # Flujo de respuesta limpia fuera de <think>
                            clean_text += token
                            sentence_buffer += token
                            yield {"type": "token", "content": token, "full_text": clean_text}

                            m = re.search(r'([.!?\n])(\s+|$)', sentence_buffer)
                            if m and len(sentence_buffer.strip()) >= 15:
                                idx = m.end()
                                candidate = sentence_buffer[:idx].strip()
                                if candidate:
                                    yield {"type": "sentence", "content": candidate}
                                sentence_buffer = sentence_buffer[idx:]

                        if sentence_buffer.strip():
                            yield {"type": "sentence", "content": sentence_buffer.strip()}

                        # Al terminar, si es planificación de metas, extraer pasos automáticamente y cargarlos en tareas
                        final_clean = clean_text.strip() if clean_text.strip() else re.sub(r'<think>[\s\S]*?</think>', '', accumulated_text).strip()
                        if is_plan and self.task_manager:
                            step_matches = re.findall(r'\[PASO \d+:\s*([^\]]+)\]', final_clean, re.IGNORECASE)
                            if step_matches:
                                self.task_manager.add_plan_steps(step_matches)
                                yield {"type": "plan_steps", "steps": step_matches}

                        # Auto-Memoria pasiva: extraer hechos del usuario
                        learned_fact = self.memory.auto_extract_facts(user_prompt)
                        if learned_fact:
                            self._log_activity("Memoria", "Auto-Memoria Aprendida", learned_fact)
                            yield {"type": "auto_memory", "fact": learned_fact}

                        self.history.append({"role": "user", "content": user_prompt})
                        self.history.append({"role": "assistant", "content": final_clean})
                        self._save_session()
                        InstantCache.put_cache(user_prompt, final_clean)
                        if len(self.history) > self.max_history_turns * 2:
                            self.history = self.history[-(self.max_history_turns * 2):]
                    else:
                        err = f"Error de Ollama ({response.status_code}): {response.text}"
                        logger.error(err)
                        yield {"type": "error", "content": "Hubo un problema al procesar la respuesta con el modelo seleccionado."}
            except requests.exceptions.Timeout:
                yield {"type": "error", "content": "La consulta tardó más de lo esperado en responder. Tu procesador puede estar saturado."}
            except Exception as e:
                logger.error(f"Error en streaming de IA: {e}")
                yield {"type": "error", "content": f"Ocurrió un error inesperado al consultar a la IA: {str(e)}"}

        finally:
            if self._chat_lock.locked():
                self._chat_lock.release()


    def _execute_chat(
        self,
        user_prompt: str,
        clipboard_text: Optional[str] = None,
        force_web_search: bool = False,
        turbo: Optional[bool] = None
    ) -> str:
        is_turbo = self.turbo_mode if turbo is None else bool(turbo)
        p_clean = user_prompt.lower()

        # 1. Herramientas directas de sistema y memoria
        tool_reply = self._check_system_tools(user_prompt)
        if tool_reply:
            self.history.append({"role": "user", "content": user_prompt})
            self.history.append({"role": "assistant", "content": tool_reply})
            return tool_reply

        # 1b. Caché Instantáneo (< 1ms) para saludos, cortesías o consultas repetidas
        user_name = self.memory.get_user_name()
        salutation = self.memory.get_salutation()
        if getattr(self, "friend_mode", False):
            tone = getattr(self, "call_tone", "amigo")
            instant_reply = InstantCache.get_instant_friend_reply(user_prompt, user_name, salutation, tone=tone)
        else:
            instant_reply = InstantCache.get_instant_reply(user_prompt, user_name, salutation)

        if instant_reply:
            self.history.append({"role": "user", "content": user_prompt})
            self.history.append({"role": "assistant", "content": instant_reply})
            return instant_reply

        # 2. Visión de Pantalla Multimodal ("mira mi pantalla", "qué ves en mi pantalla")
        vision_triggers = [
            "mira mi pantalla", "qué ves en mi pantalla", "que ves en mi pantalla",
            "analiza mi pantalla", "mira la pantalla", "captura de pantalla",
            "ayúdame con mi pantalla", "ayudame con mi pantalla",
            "qué hay en mi pantalla", "que hay en mi pantalla",
            "qué ves aquí", "que ves aqui", "lee mi pantalla", "qué ves", "que ves"
        ]
        if any(vt in p_clean for vt in vision_triggers) and ("pantalla" in p_clean or "ves" in p_clean or "captura" in p_clean):
            self._log_activity("Visión", "Captura de Pantalla", "Capturando y analizando interfaz en vivo...")
            screen_data = F3nixTools.capture_screen()
            if not screen_data.get("success"):
                return f"No se pudo capturar la pantalla: {screen_data.get('error')}"

            base64_img = screen_data.get("base64")

            # Detectar si el modelo actual o alguno instalado soporta visión
            installed = self.list_installed_models()
            vision_keywords = ["vision", "llava", "moondream", "minicpm", "bakllava"]

            def is_vision(m_name: str) -> bool:
                return any(k in m_name.lower() for k in vision_keywords)

            vision_model = None
            if is_vision(self.current_model):
                vision_model = self.current_model
            else:
                for candidate in installed:
                    if is_vision(candidate):
                        vision_model = candidate
                        break

            if vision_model:
                self._log_activity("Visión", f"Inferencia Multimodal ({vision_model})", "Enviando imagen a Ollama...")
                vision_prompt = (
                    f"Estás viendo una captura en tiempo real de la pantalla del usuario ({self.memory.data.get('user_name', 'Fenix')}). "
                    f"Consulta del usuario: «{user_prompt}». "
                    f"Describe concisamente lo que ves en la pantalla y proporciona una respuesta clara y directa en español."
                )
                payload = {
                    "model": vision_model,
                    "messages": [
                        {
                            "role": "user",
                            "content": vision_prompt,
                            "images": [base64_img]
                        }
                    ],
                    "stream": False,
                    "options": {
                        "temperature": 0.4,
                        "num_predict": 300,
                        "num_ctx": 2048
                    }
                }
                try:
                    res = requests.post(f"{self.base_url}/api/chat", json=payload, timeout=60)
                    if res.status_code == 200:
                        analysis = res.json().get("message", {}).get("content", "")
                        self.history.append({"role": "user", "content": f"[Captura de Pantalla enviada]: {user_prompt}"})
                        self.history.append({"role": "assistant", "content": analysis})
                        self._log_activity("Visión", "Análisis Completado", f"{len(analysis)} caracteres generados")
                        return analysis
                    else:
                        logger.error(f"Error en inferencia de visión: {res.status_code} {res.text}")
                except Exception as e:
                    logger.error(f"Error consultando modelo de visión: {e}")

            return (
                "He capturado tu pantalla en tiempo real con éxito. Sin embargo, tu cerebro actual "
                f"('{self.current_model}') es de sólo texto y no puede procesar imágenes directamente.\n\n"
                "👁️ **Para que F3NIX pueda 'ver' tu pantalla con sus propios ojos:**\n"
                "Necesitas un modelo con visión como **Moondream 2** (1.7 GB, súper ligero) o **LLaVA 7B**.\n"
                "👉 Abre el menú de F3NIX y selecciona **'📥 Instalar Nuevos Cerebros'** para descargarlo."
            )

        # 3. Búsqueda Web en Vivo (DuckDuckGo Lite)
        search_triggers = [
            "busca en internet", "buscar en internet", "busca en la web", "buscar en la web",
            "noticias de", "precio de", "cotización de", "cotizacion de", "quién ganó", "quien gano",
            "quién es", "quien es", "dólar hoy", "dolar hoy", "clima hoy", "resultado de",
            "partido de hoy", "noticias hoy", "novedades de"
        ]
        needs_web_search = force_web_search or any(st in p_clean for st in search_triggers)

        web_context = ""
        if needs_web_search:
            clean_query = user_prompt
            for st in search_triggers:
                clean_query = clean_query.replace(st, "")
            clean_query = clean_query.strip(" :¿?.,")
            if not clean_query:
                clean_query = user_prompt

            import datetime
            today_str = datetime.datetime.now().strftime("%d/%m/%Y")
            logger.info(f"Ejecutando búsqueda web DuckDuckGo para: {clean_query}")
            self._log_activity("Búsqueda Web", "DuckDuckGo Live Search", clean_query)
            search_results = F3nixTools.search_web(clean_query)
            web_context = f"\n[DATOS DE INTERNET ({today_str})]:\n{search_results}\n"

        # 4. Inyección inteligente de Documento cargado (Drag & Drop)
        doc_context = ""
        if self.active_document:
            doc_snippet = self.active_document[:2500]
            doc_context = f"\n[DOCUMENTO CARGADO ({self.active_document_name})]:\n```\n{doc_snippet}\n```\n"
            self._log_activity("Documentos", "Inyección de Contexto", self.active_document_name or "Archivo")

        # 4b. Inyección inteligente de RAG Local
        rag_context = ""
        if self.rag and self.rag.has_index():
            rag_snippets = self.rag.format_rag_context(user_prompt)
            if rag_snippets:
                rag_context = f"\n{rag_snippets}\n"
                self._log_activity("RAG Local", "Búsqueda en Proyecto", f"Contexto de {self.rag.current_folder_name}")

        # 5. Inyección inteligente de Portapapeles
        clip_context = ""
        clipboard_triggers = [
            "copié", "copie", "portapapeles", "código", "codigo",
            "analiza esto", "revisa esto", "explica esto", "corrige esto",
            "qué ves en el portapapeles", "pegué esto", "lo copiado"
        ]
        has_clipboard_trigger = any(t in p_clean for t in clipboard_triggers)

        if has_clipboard_trigger and clipboard_text and clipboard_text.strip():
            clip_snippet = clipboard_text.strip()
            if len(clip_snippet) > 2000:
                clip_snippet = clip_snippet[:1990] + "\n... [Texto recortado]"
            clip_context = f"\n[PORTAPAPELES DE WINDOWS]:\n```\n{clip_snippet}\n```\n"
            self._log_activity("Portapapeles", "Lectura de Texto Copiado", f"{len(clip_snippet)} caracteres")

        # 6. Memoria Inteligente en 2 Capas (Ultra-Ligera por defecto, Profunda bajo demanda)
        memory_triggers = [
            "recuerda", "acuerda", "sabes de mi", "sabes de mí", "quién soy", "quien soy",
            "mi proyecto", "mis proyectos", "mis metas", "mi vida", "consejo", "decisión",
            "decision", "opinas", "ayúdame a elegir", "ayudame a elegir", "plan", "rutina",
            "familia", "hijo", "entrenamiento", "finanzas", "bóveda", "boveda"
        ]
        needs_deep_memory = any(mt in p_clean for mt in memory_triggers)

        salutation = self.memory.get_salutation()
        if needs_deep_memory:
            memory_block = self.memory.get_memory_context()
        else:
            user_name = self.memory.get_user_name()
            tone = self.memory.data.get("tone_preference", "Directo, conciso y amigable")
            memory_block = f"[IDENTIDAD]:\n• Usuario: {user_name} ({salutation}) | Tono: {tone}"

        # 6b. Detección de Modo Abogado del Diablo (Steelman) y Modo Planificador Autónomo
        steelman_triggers = [
            "abogado del diablo", "cuestiona mi idea", "cuestiona este plan", "critica mi plan",
            "critica mi propuesta", "destruye mi propuesta", "destruye este plan", "puntos ciegos",
            "contraargumenta", "steelman", "criterio firme", "evalúa este dilema", "evalua este dilema"
        ]
        is_steelman = any(st in p_clean for st in steelman_triggers)

        plan_triggers = [
            "planifica", "planificame", "planifícame", "crea un plan para", "diseña un plan para",
            "desglosa la meta", "desglosa este objetivo", "plan de acción para", "plan de accion para"
        ]
        is_plan = any(pt in p_clean for pt in plan_triggers)

        # Conciencia de ventana activa en primer plano (<0.1ms, zero-latency)
        win_info = F3nixTools.get_active_window_info()
        desktop_context = ""
        if win_info.get("app_name") not in ["Explorador de Windows", "Ventana de Windows"]:
            desktop_context = f"\n[VENTANA ACTIVA]: {win_info['app_name']} - «{win_info['title'][:60]}»\n"

        current_extras = f"{rag_context}{web_context}{doc_context}{clip_context}{desktop_context}"
        has_external_context = bool(
            (web_context and web_context.strip()) or
            (doc_context and doc_context.strip()) or
            (rag_context and rag_context.strip())
        )
        is_friend = getattr(self, "friend_mode", False)

        # RAG Constitucional Selectivo
        const_block = ""
        if is_steelman or self.reasoning.should_inject_constitution(user_prompt):
            const_block = self.reasoning.retrieve_relevant_constitution(user_prompt, max_modules=2, max_chars=1300)

        if is_friend:
            system_prompt = self._build_call_personality_prompt(salutation, memory_block)
            if const_block and getattr(self, "call_tone", "amigo") == "director":
                system_prompt += f"\n\n[CONSTITUCIÓN ACTIVA]:\n{const_block}"
            tone_label = getattr(self, "call_tone", "amigo").upper()
            user_turn_content = f"{current_extras}[LLAMADA VOZ A VOZ ({tone_label})]:\n{user_prompt}" if current_extras.strip() else user_prompt
        elif is_steelman:
            system_prompt = self.reasoning.build_director_system_prompt(salutation, topic=user_prompt)
            user_turn_content = self.reasoning.build_deliberation_prompt(user_prompt, salutation, context=current_extras)
        elif is_plan:
            system_prompt = (
                f"Eres el Agente Planificador Autónomo F3NIX de {salutation}.\n"
                "Tu misión es descomponer cualquier meta, objetivo o proyecto en exactamente 3 a 5 pasos secuenciales y accionables.\n"
                "REGLAS DE FORMATO OBLIGATORIAS:\n"
                "1. Cada paso debe comenzar estrictamente con el patrón: [PASO X: Título concreto de la tarea]\n"
                "2. Debajo de cada etiqueta, explica en 1 a 2 oraciones qué debe ejecutarse.\n"
                "3. Concluye con un resumen motivador indicando por qué paso comenzar hoy.\n"
                f"{memory_block}"
            )
            if const_block:
                system_prompt += f"\n\n[CONSTITUCIÓN MENTAL APLICABLE]:\n{const_block}"
            user_turn_content = f"{current_extras}[META A PLANIFICAR]:\n{user_prompt}" if current_extras.strip() else user_prompt
        else:
            system_prompt = (
                f"Eres F3NIX, el asistente de escritorio de IA para Windows 11 de {salutation}.\n"
                "DIRECTIVAS FUNDAMENTALES:\n"
                "1. Responde SIEMPRE en español de forma natural, ágil y profesional.\n"
                "2. CONCISIÓN: Para saludos ('hola', 'qué tal') o charlas informales, responde de forma breve y amigable (1 a 2 oraciones). NUNCA generes respuestas excesivamente largas o innecesarias ante un simple saludo.\n"
                "3. PRECISIÓN: Si te solicitan explicaciones técnicas, código o planes, sé claro, estructurado y directo al grano.\n\n"
                f"{memory_block}"
            )
            if const_block:
                system_prompt += f"\n\n=== PRINCIPIOS CONSTITUCIONALES ACTIVADOS PARA ESTA CONSULTA ===\n{const_block}"
            user_turn_content = f"{current_extras}[CONSULTA]:\n{user_prompt}" if current_extras.strip() else user_prompt

        # Motor Híbrido de 3 Velocidades (Groq LPU + fallback automático a Ollama)
        if self.is_hybrid_active():
            route = self.select_groq_route(
                user_prompt,
                is_friend=is_friend,
                is_steelman=is_steelman,
                is_plan=is_plan,
                has_external_context=has_external_context,
                is_turbo=is_turbo
            )
            groq_tokens = [
                c.get("content", "")
                for c in self._stream_groq_unified(
                    user_prompt=user_prompt,
                    user_turn_content=user_turn_content,
                    system_prompt=system_prompt,
                    route=route,
                    is_plan=is_plan,
                    is_friend=is_friend
                )
                if c.get("type") == "token"
            ]
            if groq_tokens:
                return "".join(groq_tokens).strip()

        if not self.is_server_online():
            return "Error: No se pudo conectar con Ollama. Asegúrate de que el servicio esté iniciado en tu sistema."

        # Detección de necesidad de profundidad técnica o concisión rápida
        is_deep_request = any(w in p_clean for w in [
            "código", "codigo", "explica a fondo", "detalle", "detallado",
            "paso a paso", "analiza a fondo", "escribe un", "redacta un", "estrategia"
        ]) or is_steelman

        # num_predict: más tokens cuando hay contexto externo para no cortar la respuesta a mitad
        if getattr(self, "friend_mode", False):
            num_tokens = 60
            ctx_size = 512
        elif is_turbo:
            num_tokens = 90
            ctx_size = 1024
        elif is_steelman:
            num_tokens = 550
            ctx_size = 2048
        elif is_plan:
            num_tokens = 450
            ctx_size = 2048
        elif has_external_context:
            num_tokens = 600
            ctx_size = 2048
        elif is_deep_request:
            num_tokens = 400
            ctx_size = 2048
        else:
            num_tokens = 130
            ctx_size = 1536

        # Smart Router: Selección óptima del modelo
        model_to_use, brain_badge = self.select_optimal_model(user_prompt, is_turbo=is_turbo, has_image=False)
        self._log_activity("Inferencia", f"Cerebro {model_to_use} ({brain_badge})", "Generando respuesta...")

        # Optimización de CPU para Intel Core i5
        options = {
            "temperature": 0.8 if getattr(self, "friend_mode", False) else (0.4 if is_turbo else 0.7),
            "num_predict": num_tokens,
            "repeat_penalty": 1.15 if getattr(self, "friend_mode", False) else 1.1,
            "num_thread": 4,
            "num_ctx": ctx_size,
            "top_k": 30
        }

        # Enviar estructura limpia con ventana deslizante para no inflar prefill en CPU
        recent_history = self.history[-4:] if len(self.history) > 4 else self.history
        messages = [{"role": "system", "content": system_prompt}]
        for turn in recent_history:
            messages.append(turn)
        messages.append({"role": "user", "content": user_turn_content})

        payload = {
            "model": model_to_use,
            "messages": messages,
            "stream": False,
            "keep_alive": "60m",
            "options": options
        }

        try:
            response = self._http.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=90
            )

            if response.status_code == 200:
                result = response.json()
                raw_message = result.get("message", {}).get("content", "").strip()
                # Limpiar cualquier residuo de etiquetas <think>...</think>
                assistant_message = re.sub(r'<think>[\s\S]*?</think>', '', raw_message).strip()

                # Si es un plan de acción, extraer pasos automáticamente y cargarlos en tareas
                if is_plan and self.task_manager:
                    step_matches = re.findall(r'\[PASO \d+:\s*([^\]]+)\]', assistant_message, re.IGNORECASE)
                    if step_matches:
                        self.task_manager.add_plan_steps(step_matches)

                # Auto-Memoria pasiva: extraer hechos del usuario
                learned_fact = self.memory.auto_extract_facts(user_prompt)
                if learned_fact:
                    self._log_activity("Memoria", "Auto-Memoria Aprendida", learned_fact)

                # Guardar en historial solo el diálogo limpio sin inflar contexto
                self.history.append({"role": "user", "content": user_prompt})
                self.history.append({"role": "assistant", "content": assistant_message})
                self._save_session()
                InstantCache.put_cache(user_prompt, assistant_message)
                if len(self.history) > self.max_history_turns * 2:
                    self.history = self.history[-(self.max_history_turns * 2):]
                return assistant_message
            else:
                error_msg = f"Error de Ollama ({response.status_code}): {response.text}"
                logger.error(error_msg)
                return "Hubo un problema al procesar la respuesta con el modelo seleccionado."
        except requests.exceptions.Timeout:
            return "La consulta tardó más de lo esperado en responder. Tu procesador puede estar saturado."
        except Exception as e:
            logger.error(f"Error en consulta a la IA: {e}")
            return f"Ocurrió un error inesperado al consultar a la IA: {str(e)}"
