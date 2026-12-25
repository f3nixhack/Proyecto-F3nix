"""
Suite de verificación end-to-end para los 6 Superpoderes de Proyecto F3NIX:
1. Dictado Inteligente Global (Ctrl+Alt+D)
2. Recorte Rápido de Pantalla + IA (Ctrl+Alt+R + winocr)
3. Resumidor Real de Reuniones / Videos (Groq Whisper + duración libre + auto-tareas)
4. Voces Argentinas (Tomás/Elena) + Fallback 100% Offline (Windows SAPI5)
5. Acta Automática al colgar la Llamada + Ctrl+Alt+L + mejoras de F3nixCallDialog
6. Recordatorios Persistentes por Hora Exacta y Diarios (ReminderManager)
"""

import os
import sys
import json
import time
import tempfile
import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt6.QtWidgets import QApplication
app = QApplication.instance() or QApplication(sys.argv)


def _load_groq_key():
    if os.path.exists("f3nix_secrets.json"):
        with open("f3nix_secrets.json", "r", encoding="utf-8") as f:
            return json.load(f).get("groq_api_key")
    return os.environ.get("GROQ_API_KEY")


def test_1_smart_dictation(ai):
    print("\n=== TEST 1: Dictado Inteligente Global (Ctrl+Alt+D) ===")
    t0 = time.perf_counter()
    p_es = ai.polish_dictated_text("eh este hola juan queria saber si podes revisar el servidor manana a la tarde")
    dt = (time.perf_counter() - t0) * 1000
    print(f"  ES ({dt:.0f}ms): {p_es}")
    assert p_es and len(p_es) > 15, "Dictado ES vacío"
    assert not p_es.lower().startswith("eh "), "No limpió muletilla inicial"

    p_en = ai.polish_dictated_text("en inglés: hola equipo, ya subí el arreglo a producción")
    print(f"  EN: {p_en}")
    assert any(w in p_en.lower() for w in ["team", "production", "fix", "hello", "hi", "pushed", "uploaded"]), f"Traducción inesperada: {p_en}"

    p_formal = ai.polish_dictated_text("formal: che decile al cliente que mañana le mandamos el presupuesto")
    print(f"  FORMAL: {p_formal}")
    assert p_formal and "che " not in p_formal.lower(), f"No formalizó: {p_formal}"

    from core.voice_listener import VoiceListener
    vl = VoiceListener(groq_api_key=None)
    assert hasattr(vl, "dictation_ready") and hasattr(vl, "dictation_state_changed")
    assert hasattr(vl, "toggle_manual_recording")
    print("  ✓ Señales y pulido de Dictado Inteligente verificados.")


def test_2_snip_and_ask(ai):
    print("\n=== TEST 2: Recorte Rápido de Pantalla + IA (Ctrl+Alt+R + winocr) ===")
    from PIL import Image, ImageDraw, ImageFont
    from ui.snip_overlay import ScreenSnipOverlay, extract_text_from_pil, pil_to_base64_jpeg

    # Crear imagen sintética simulando un error de consola
    img = Image.new("RGB", (900, 180), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/consola.ttf", 28)
    except Exception:
        font = ImageFont.load_default()
    draw.text((25, 45), "TypeError: can only concatenate str (not int) to str", fill=(10, 10, 10), font=font)
    draw.text((25, 100), "File app.py, line 42: msg = 'Total: ' + 150", fill=(10, 10, 10), font=font)

    t0 = time.perf_counter()
    ocr_text = extract_text_from_pil(img)
    dt_ocr = (time.perf_counter() - t0) * 1000
    print(f"  winocr ({dt_ocr:.0f}ms): {ocr_text!r}")
    assert "TypeError" in ocr_text or "concatenate" in ocr_text, f"OCR falló: {ocr_text!r}"

    b64 = pil_to_base64_jpeg(img)
    assert len(b64) > 500

    t1 = time.perf_counter()
    ans = ai.analyze_snipped_ocr(ocr_text)
    dt_ai = (time.perf_counter() - t1) * 1000
    print(f"  IA OCR ({dt_ai:.0f}ms): {ans[:160].replace(chr(10), ' ')}...")
    assert ans and any(k in ans.lower() for k in ["str(", "string", "entero", "int", "f-string", "cadena", "concaten"]), f"Respuesta inesperada: {ans}"

    overlay = ScreenSnipOverlay()
    assert hasattr(overlay, "snip_completed") and hasattr(overlay, "snip_cancelled")
    print("  ✓ winocr + análisis IA + ScreenSnipOverlay verificados.")


def test_3_meeting_summarizer(ai):
    print("\n=== TEST 3: Resumidor de Reuniones / Videos + Auto-Tareas ===")
    from core.system_audio_listener import SystemAudioListener
    from core.task_manager import TaskManager

    with tempfile.TemporaryDirectory() as tmpdir:
        tm_path = os.path.join(tmpdir, "tasks.json")
        tm = TaskManager(filepath=tm_path)
        listener = SystemAudioListener(ai_engine=ai, task_manager=tm)

        callback_captured = []
        transcript = (
            "Bueno equipo, cerramos la reunión de sprint. El servidor de producción quedó estable tras el parche "
            "y el tiempo de respuesta bajó a 200 milisegundos. Quedan dos compromisos claros para esta semana: "
            "primero, Miguel tiene que enviar el presupuesto actualizado a Carlos antes del viernes; "
            "segundo, debemos renovar el certificado SSL del dominio principal mañana a primera hora."
        )
        summary = listener.summarize_transcript(transcript, on_tasks_added=lambda tks: callback_captured.extend(tks))
        print(f"  Resumen generado:\n    {summary[:240].replace(chr(10), ' | ')}...")
        assert summary and len(summary) > 40, "Resumen demasiado corto"
        tasks = tm.get_all_tasks()
        print(f"  Tareas extraídas automáticamente ({len(tasks)}): {[t['text'] for t in tasks]}")
        assert len(tasks) >= 1, "No extrajo ninguna tarea accionable de la reunión"
        assert len(callback_captured) >= 1, "No disparó callback on_tasks_added"
        print("  ✓ Resumen ejecutivo + extracción automática de tareas verificados.")


def test_4_argentine_voices_and_offline_sapi5():
    print("\n=== TEST 4: Voces Argentinas + Fallback 100% Offline (Windows SAPI5) ===")
    from core.voice_speaker import VoiceSpeaker, AVAILABLE_VOICES

    assert "es-AR-TomasNeural" in AVAILABLE_VOICES, "Falta es-AR-TomasNeural"
    assert "es-AR-ElenaNeural" in AVAILABLE_VOICES, "Falta es-AR-ElenaNeural"

    # Verificar que Windows SAPI5 enumera al menos una voz en español instalada en el SO
    import win32com.client
    sp = win32com.client.Dispatch("SAPI.SpVoice")
    sapi_voices = [str(sp.GetVoices().Item(i).GetDescription()) for i in range(sp.GetVoices().Count)]
    es_sapi = [v for v in sapi_voices if any(k in v.lower() for k in ["spanish", "español", "sabina", "helena"])]
    print(f"  Voces Windows SAPI5 en español detectadas: {es_sapi}")
    assert len(es_sapi) >= 1, f"No se encontraron voces SAPI5 en español: {sapi_voices}"

    # Verificar ruta offline_only sin reproducir audio real (mock de _speak_sapi5)
    speaker = VoiceSpeaker(voice="es-AR-TomasNeural", offline_only=True)
    assert speaker.current_voice == "es-AR-TomasNeural"
    assert speaker.offline_only is True
    called_texts = []
    speaker._speak_sapi5 = lambda txt: (called_texts.append(txt), True)[1]
    speaker._speak_worker("Probando voz local sin internet.")
    assert called_texts == ["Probando voz local sin internet."], f"No usó ruta offline SAPI5: {called_texts}"

    speaker.set_offline_only(False)
    assert speaker.offline_only is False
    print("  ✓ Voces argentinas + SAPI5 offline verificados.")


def test_5_call_dialog_and_auto_minutes(ai):
    print("\n=== TEST 5: Acta Automática de Llamada + Mejoras F3nixCallDialog ===")
    from ui.call_dialog import F3nixCallDialog
    from core.memory_vault import MemoryVault
    from core.task_manager import TaskManager

    dialog = F3nixCallDialog(current_tone="amigo", hands_free=True)
    assert hasattr(dialog, "manual_mic_toggled")
    assert hasattr(dialog, "user_speech_received")
    assert hasattr(dialog, "assistant_speech_received")
    assert hasattr(dialog, "call_state_changed")

    dialog.set_manual_recording_visual(True)
    assert dialog.is_manual_recording is True and dialog.mic_btn.text() == "⏹️"
    dialog.set_manual_recording_visual(False)
    assert dialog.is_manual_recording is False and dialog.mic_btn.text() == "🎙️"

    dialog.apply_call_state("speaking")
    assert dialog.call_avatar.call_state == "speaking"
    dialog.apply_call_state("listening")
    assert dialog.call_avatar.call_state == "listening"

    dialog.update_user_speech("Che, decidimos lanzar la beta el lunes que viene.")
    dialog.update_assistant_speech("¡Excelente decisión! ¿Qué te falta cerrar antes del lunes?", is_final=True)
    dialog.update_user_speech("Me falta probar el instalador EXE y mandarle el link a Lucas.")
    dialog.update_assistant_speech("Perfecto, lo dejamos anotado entonces.", is_final=True)
    assert len(dialog.call_history) == 4
    turns = list(dialog.call_history)
    dialog.end_call()

    # Probar summarize_call_session usando bóveda y tareas temporales para NO ensuciar datos reales
    orig_mem, orig_tm = ai.memory, ai.task_manager
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_mem = MemoryVault(filepath=os.path.join(tmpdir, "mem.json"))
            temp_tm = TaskManager(filepath=os.path.join(tmpdir, "tasks.json"))
            ai.memory = temp_mem
            ai.task_manager = temp_tm

            # Llamada corta (< 2 turnos usuario) NO debe generar acta
            short_res = ai.summarize_call_session([{"role": "user", "text": "hola"}])
            assert short_res["saved"] is False

            # Llamada real (>= 2 turnos usuario) SÍ genera acta y guarda en memoria + tareas
            res = ai.summarize_call_session(turns)
            print(f"  Acta generada: {res}")
            assert res["saved"] is True and res["summary"], "No guardó acta de llamada"
            facts = [f["text"] for f in temp_mem.data.get("facts", [])]
            assert any("Acta de llamada" in f for f in facts), f"No guardó en MemoryVault: {facts}"
            tasks = [t["text"] for t in temp_tm.get_all_tasks()]
            print(f"  Tareas extraídas de la llamada: {tasks}")
            assert len(tasks) >= 1, "No extrajo tareas pendientes de la llamada"
    finally:
        ai.memory, ai.task_manager = orig_mem, orig_tm
    print("  ✓ F3nixCallDialog + Acta Automática verificados.")


def test_6_persistent_reminders(ai):
    print("\n=== TEST 6: Recordatorios Persistentes por Hora Exacta y Diarios ===")
    from core.reminder_manager import ReminderManager

    # 1. Parser de lenguaje natural español
    r1 = ReminderManager.parse_reminder_command("acordame a las 18:30 revisar el deploy")
    assert r1 == {"hour": 18, "minute": 30, "tomorrow": False, "recurrence": "once", "label": "revisar el deploy"}, r1

    r2 = ReminderManager.parse_reminder_command("recuérdame mañana a las 9 llamar al cliente")
    assert r2["hour"] == 9 and r2["minute"] == 0 and r2["tomorrow"] is True and r2["recurrence"] == "once", r2

    r3 = ReminderManager.parse_reminder_command("todos los días a las 09:00 dame mi briefing")
    assert r3["hour"] == 9 and r3["minute"] == 0 and r3["recurrence"] == "daily" and "briefing" in r3["label"].lower(), r3

    r4 = ReminderManager.parse_reminder_command("pon un recordatorio a las 7 de la tarde entrenar")
    assert r4["hour"] == 19 and r4["minute"] == 0 and "entrenar" in r4["label"].lower(), r4

    # 2. Persistencia en disco + disparo + recurrencia diaria
    with tempfile.TemporaryDirectory() as tmpdir:
        rem_file = os.path.join(tmpdir, "reminders.json")
        base_now = datetime.datetime(2026, 12, 25, 10, 0, 0)
        rm = ReminderManager(filepath=rem_file)
        rm.add_reminder("revisar el deploy", hour=18, minute=30, recurrence="once", now=base_now)
        rm.add_reminder("dame mi briefing", hour=9, minute=0, recurrence="daily", now=base_now)

        # Recargar desde disco simulando reinicio de Windows
        rm2 = ReminderManager(filepath=rem_file)
        assert len(rm2.get_active_reminders()) == 2

        # Simular avance a las 18:31 -> debe disparar 'revisar el deploy' y desactivarlo
        fired1 = rm2.check_due(now=datetime.datetime(2026, 12, 25, 18, 31, 0))
        assert len(fired1) == 1 and fired1[0]["label"] == "revisar el deploy"
        assert len(rm2.get_active_reminders()) == 1  # solo queda el diario

        # Simular avance al día siguiente 09:01 -> debe disparar 'dame mi briefing' Y reprogramarlo para el 27
        fired2 = rm2.check_due(now=datetime.datetime(2026, 12, 26, 9, 1, 0))
        assert len(fired2) == 1 and fired2[0]["label"] == "dame mi briefing"
        rem_after = rm2.get_active_reminders()
        assert len(rem_after) == 1 and rem_after[0]["next_trigger_iso"].startswith("2026-12-27T09:00")

        # 3. Integración con AIEngine._check_system_tools()
        orig_rm = ai.reminder_manager
        try:
            ai.reminder_manager = ReminderManager(filepath=os.path.join(tmpdir, "ai_rem.json"))
            resp_add = ai._check_system_tools("acordame a las 18:30 revisar el deploy")
            assert resp_add and "18:30" in resp_add and "revisar el deploy" in resp_add, resp_add
            resp_list = ai._check_system_tools("qué recordatorios tengo")
            assert resp_list and "revisar el deploy" in resp_list, resp_list
            resp_del = ai._check_system_tools("cancela el recordatorio de deploy")
            assert resp_del and "cancelado" in resp_del.lower(), resp_del
            assert len(ai.reminder_manager.get_active_reminders()) == 0
        finally:
            ai.reminder_manager = orig_rm
    print("  ✓ Parser natural, persistencia, disparo diario y comandos de AIEngine verificados.")


def test_7_hud_wiring():
    print("\n=== TEST 7: Señales HUD (FloatingAvatar) ===")
    from ui.floating_avatar import FloatingAvatar
    hud = FloatingAvatar()
    assert hasattr(hud, "trigger_smart_dictation_requested")
    assert hasattr(hud, "trigger_snip_overlay_requested")
    assert hasattr(hud, "tasks_updated")
    assert "15m" in hud.audio_summary_btn.toolTip()
    hud.close()
    print("  ✓ Señales y controles de FloatingAvatar verificados.")


if __name__ == "__main__":
    from core.ai_engine import AIEngine
    groq_key = _load_groq_key()
    print(f"Iniciando suite de 6 superpoderes (Groq activo: {bool(groq_key)})...")
    ai = AIEngine(groq_api_key=groq_key, local_only_mode=False)

    test_1_smart_dictation(ai)
    test_2_snip_and_ask(ai)
    test_3_meeting_summarizer(ai)
    test_4_argentine_voices_and_offline_sapi5()
    test_5_call_dialog_and_auto_minutes(ai)
    test_6_persistent_reminders(ai)
    test_7_hud_wiring()
    print("\n✅ ¡LOS 6 SUPERPODERES + INTEGRACIÓN HUD PASARON TODAS LAS PRUEBAS CON ÉXITO!")
