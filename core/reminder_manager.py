"""
F3NIX Persistent Reminder Manager
Recordatorios persistentes por hora exacta y recurrentes diarios que sobreviven reinicios de Windows.
Soporta comandos naturales en español:
  - "acordame a las 18:30 revisar el deploy"
  - "recuérdame mañana a las 10:00 llamar al cliente"
  - "todos los días a las 9:00 dame mi briefing"
  - "qué recordatorios tengo" / "cancela los recordatorios"
"""

import os
import re
import json
import time
import uuid
import logging
import datetime
import threading
from typing import List, Dict, Any, Optional, Callable

logger = logging.getLogger(__name__)

REMINDERS_FILE = "f3nix_reminders.json"


class ReminderManager:
    def __init__(self, filepath: str = REMINDERS_FILE):
        self.filepath = filepath
        self._lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._on_trigger: Optional[Callable[[Dict[str, Any]], None]] = None
        self.reminders: List[Dict[str, Any]] = self._load()

    def _load(self) -> List[Dict[str, Any]]:
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
            except Exception as e:
                logger.error(f"Error cargando recordatorios ({self.filepath}): {e}")
        return []

    def _save(self):
        try:
            with open(self.filepath, "w", encoding="utf-8") as f:
                json.dump(self.reminders, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Error guardando recordatorios ({self.filepath}): {e}")

    def add_reminder(
        self,
        label: str,
        hour: int,
        minute: int = 0,
        tomorrow: bool = False,
        recurrence: str = "once",
        now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        """Crea y persiste un recordatorio por hora exacta (único o diario)."""
        ref_now = now or datetime.datetime.now()
        target = ref_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if tomorrow:
            target += datetime.timedelta(days=1)
        elif target <= ref_now:
            target += datetime.timedelta(days=1)

        item = {
            "id": uuid.uuid4().hex[:8],
            "label": (label or "Recordatorio F3NIX").strip(),
            "hour": hour,
            "minute": minute,
            "recurrence": recurrence if recurrence in ("once", "daily") else "once",
            "next_trigger_iso": target.isoformat(timespec="seconds"),
            "active": True,
            "created_at": ref_now.isoformat(timespec="seconds")
        }
        with self._lock:
            self.reminders.append(item)
            self._save()
        logger.info(f"Recordatorio guardado: {item['label']} -> {item['next_trigger_iso']} ({item['recurrence']})")
        return item

    def get_active_reminders(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.reminders if r.get("active", True)]

    def clear_all_reminders(self) -> int:
        with self._lock:
            count = sum(1 for r in self.reminders if r.get("active", True))
            self.reminders = []
            self._save()
        return count

    def cancel_matching(self, keyword: str) -> int:
        kw = (keyword or "").strip().lower()
        if not kw:
            return 0
        removed = 0
        with self._lock:
            new_list = []
            for r in self.reminders:
                if r.get("active", True) and kw in r.get("label", "").lower():
                    removed += 1
                    continue
                new_list.append(r)
            self.reminders = new_list
            if removed:
                self._save()
        return removed

    def format_list(self) -> str:
        active = self.get_active_reminders()
        if not active:
            return "No tienes recordatorios programados activos."
        lines = ["⏰ Recordatorios programados:"]
        for r in active:
            dt_str = r.get("next_trigger_iso", "")[:16].replace("T", " ")
            rec = " (todos los días)" if r.get("recurrence") == "daily" else ""
            lines.append(f"• {r['hour']:02d}:{r['minute']:02d}{rec} — {r['label']} [{dt_str}]")
        return "\n".join(lines)

    @staticmethod
    def parse_reminder_command(prompt: str) -> Optional[Dict[str, Any]]:
        """
        Parsea frases naturales en español para agendar recordatorios por hora exacta o diarios.
        Ejemplos:
          - "acordame a las 18:30 revisar el deploy"
          - "recuérdame mañana a las 9 llamar al banco"
          - "todos los días a las 09:00 dame mi briefing"
          - "pon un recordatorio a las 7 de la tarde entrenar"
        """
        raw = (prompt or "").strip()
        if not raw:
            return None
        low = raw.lower()

        is_daily = any(k in low for k in ["todos los días", "todos los dias", "cada día", "cada dia", "diariamente"])
        has_trigger = is_daily or any(k in low for k in [
            "acordame", "acuérdame", "acuerdame", "recuérdame", "recuerdame",
            "recordame", "recordatorio", "avísame a las", "avisame a las", "alarma a las"
        ])
        if not has_trigger:
            return None

        # Detectar hora: "a las 18:30", "a las 9", "a la 1:15", "a las 7 de la tarde/noche/pm"
        m = re.search(r'\ba\s+l[ao]s?\s+(\d{1,2})(?:[:.](\d{2}))?(?:\s*(am|pm|de la tarde|de la noche|de la mañana|de la manana))?\b', low)
        if not m:
            return None

        hour = int(m.group(1))
        minute = int(m.group(2)) if m.group(2) else 0
        period = (m.group(3) or "").strip()

        if period in ("pm", "de la tarde", "de la noche") and 1 <= hour <= 11:
            hour += 12
        elif period in ("am", "de la mañana", "de la manana") and hour == 12:
            hour = 0

        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None

        tomorrow = any(w in low for w in ["mañana", "manana"]) and not ("de la mañana" in low or "de la manana" in low)

        # Extraer etiqueta limpia quitando el prefijo y la expresión horaria
        after_time = raw[m.end():].strip(" ,.:;-¿?¡!")
        before_time = raw[:m.start()].strip()
        # Limpiar disparadores del texto previo si el usuario puso la etiqueta ANTES de la hora
        cleaned_before = re.sub(
            r'^(?:por favor\s+)?(?:todos los d[ií]as|cada d[ií]a|acordame|acu[eé]rdame|recu[eé]rdame|recordame|'
            r'pon(?:me)?\s+un\s+recordatorio|crea\s+un\s+recordatorio|av[ií]same|alarma)\s*(?:de|que|para)?\s*',
            '',
            before_time,
            flags=re.IGNORECASE
        ).strip(" ,.:;-")
        cleaned_before = re.sub(r'\b(?:ma[ñn]ana|hoy|todos los d[ií]as|cada d[ií]a)\b', '', cleaned_before, flags=re.IGNORECASE).strip(" ,.:;-")

        label = after_time if len(after_time) >= 3 else (cleaned_before if len(cleaned_before) >= 3 else "Recordatorio programado")
        label = re.sub(r'^(?:que\s+tengo\s+que|que\s+debo|que|de|para)\s+', '', label, flags=re.IGNORECASE).strip()

        return {
            "hour": hour,
            "minute": minute,
            "tomorrow": tomorrow,
            "recurrence": "daily" if is_daily else "once",
            "label": label or "Recordatorio programado"
        }

    def check_due(self, now: Optional[datetime.datetime] = None) -> List[Dict[str, Any]]:
        """Comprueba qué recordatorios vencieron en `now`, actualiza persistencia y devuelve los disparados."""
        ref_now = now or datetime.datetime.now()
        fired: List[Dict[str, Any]] = []
        changed = False

        with self._lock:
            for r in self.reminders:
                if not r.get("active", True):
                    continue
                try:
                    due_dt = datetime.datetime.fromisoformat(r["next_trigger_iso"])
                except Exception:
                    continue
                if ref_now >= due_dt:
                    fired.append(dict(r))
                    changed = True
                    if r.get("recurrence") == "daily":
                        next_dt = due_dt + datetime.timedelta(days=1)
                        while next_dt <= ref_now:
                            next_dt += datetime.timedelta(days=1)
                        r["next_trigger_iso"] = next_dt.isoformat(timespec="seconds")
                    else:
                        r["active"] = False
            if changed:
                # Limpiar inactivos muy viejos para mantener JSON compacto
                self.reminders = [r for r in self.reminders if r.get("active", True)]
                self._save()

        return fired

    def start(self, on_trigger: Callable[[Dict[str, Any]], None], poll_seconds: float = 10.0):
        """Arranca el planificador persistente en segundo plano."""
        self._on_trigger = on_trigger
        if self._running:
            return
        self._running = True

        def _loop():
            while self._running:
                try:
                    due_items = self.check_due()
                    for item in due_items:
                        if self._on_trigger:
                            try:
                                self._on_trigger(item)
                            except Exception as cb_err:
                                logger.error(f"Error en callback de recordatorio: {cb_err}")
                except Exception as loop_err:
                    logger.error(f"Error en bucle ReminderManager: {loop_err}")
                time.sleep(poll_seconds)

        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()
        logger.info(f"ReminderManager iniciado ({len(self.get_active_reminders())} recordatorios activos).")

    def stop(self):
        self._running = False
