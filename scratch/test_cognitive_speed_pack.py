import os
import sys
import json
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from core.fenix_reasoning import FenixReasoningEngine
from core.ai_engine import AIEngine
from core.multi_agent_council import MultiAgentCouncil
from core.memory_vault import MemoryVault


def load_local_groq_key():
    if os.path.exists("f3nix_secrets.json"):
        with open("f3nix_secrets.json", "r", encoding="utf-8") as f:
            return json.load(f).get("groq_api_key")
    return os.environ.get("GROQ_API_KEY")


def test_1_constitutional_rag():
    print("=== TEST 1: RAG Constitucional Selectivo (Módulos + Casos Reales) ===")
    engine = FenixReasoningEngine()
    assert len(engine.case_blocks) >= 5, f"Se esperaban >=5 casos reales, hay {len(engine.case_blocks)}"

    # Dilema de traición -> conflict_and_limits + caso real Pablo/Confianza
    mods_betrayal = engine.match_constitutional_modules("Descubrí una traición grave de confianza de un amigo al que ayudé en mi casa")
    assert "conflict_and_limits" in mods_betrayal or "ethics_and_relationships" in mods_betrayal
    case_hit = engine.match_case_study("Descubrí una traición grave de confianza de un amigo al que ayudé en mi casa")
    assert case_hit is not None, "Debió recuperar caso empírico de traición/confianza"
    print(f"  ✓ Traición -> módulos={mods_betrayal}, caso='{case_hit['title']}'")

    # Rumor / duda -> epistemology
    mods_epist = engine.match_constitutional_modules("Me llegó un rumor sin pruebas ni evidencia verificable, ¿qué hago?")
    assert "epistemology" in mods_epist, f"Esperado epistemology en {mods_epist}"
    print(f"  ✓ Rumor -> módulos={mods_epist}")

    # Mentalidad marcial -> fighter_mindset
    mods_fight = engine.match_constitutional_modules("Alguien me busca pelea en la calle y me provoca, necesito autocontrol")
    assert "fighter_mindset" in mods_fight, f"Esperado fighter_mindset en {mods_fight}"
    print(f"  ✓ Pelea/Autocontrol -> módulos={mods_fight}")

    # Prompt técnico puro NO debe inflar con constitución
    assert engine.should_inject_constitution("Escribime un regex en python para validar emails") is False
    print("  ✓ Prompt puramente técnico no dispara inyección constitucional innecesaria.")

    # Director prompt dinámico con topic
    dir_prompt = engine.build_director_system_prompt(user_name="Fenix", topic="Un amigo me traicionó y me pide disculpas para volver")
    assert "MÓDULOS VIVOS DE LA CONSTITUCIÓN ACTIVADOS" in dir_prompt
    assert "CASO REAL DE CALIBRACIÓN MORAL" in dir_prompt
    print("  ✓ Director System Prompt inyecta módulos vivos y caso empírico dinámicamente.\n")


def test_2_hybrid_3speed_router_and_cache():
    print("=== TEST 2: Smart Router Híbrido 3-Velocidades + Switch Solo Local + Caché ===")
    groq_key = load_local_groq_key()
    ai = AIEngine(groq_api_key=groq_key, local_only_mode=False, self_critique_enabled=True)

    # 3 Velocidades
    r_fast = ai.select_groq_route("Dame 2 tips para concentrarme", is_friend=False)
    assert r_fast["model"] == "openai/gpt-oss-20b" and r_fast["tier"] == "fast"

    r_call = ai.select_groq_route("Qué hacés amigo", is_friend=True)
    assert r_call["model"] == "openai/gpt-oss-20b" and r_call["use_self_critique"] is False

    r_code = ai.select_groq_route("Refactoriza y optimiza esta función python con bug de concurrencia en mi API", is_friend=False)
    assert r_code["model"] == "qwen/qwen3.8-27b" and r_code["tier"] == "code" and r_code["use_self_critique"] is True

    r_deep = ai.select_groq_route("Evalúa este dilema estratégico y cuestiona mi idea como abogado del diablo", is_steelman=True)
    assert r_deep["model"] == "openai/gpt-oss-120b" and r_deep["tier"] == "deep" and r_deep["use_self_critique"] is True
    print(f"  ✓ Tier Fast: {r_fast['model']} | Code: {r_code['model']} | Deep: {r_deep['model']}")

    # Switch Privacidad Solo Local
    assert ai.is_hybrid_active() is True
    ai.set_local_only_mode(True)
    assert ai.is_hybrid_active() is False
    ai.set_local_only_mode(False)
    assert ai.is_hybrid_active() is True
    print("  ✓ Switch ⚡ Híbrido Groq ↔ 🔒 Solo Local verificado.")

    # Caché de modelos (TTL 60s)
    ai._models_cache = ["llama3.2:3b", "deepseek-r1:8b"]
    ai._models_cache_ts = time.time()
    t0 = time.time()
    cached = ai.list_installed_models()
    dt_ms = (time.time() - t0) * 1000.0
    assert cached == ["llama3.2:3b", "deepseek-r1:8b"] and dt_ms < 5.0
    print(f"  ✓ Caché de modelos respondió en {dt_ms:.3f}ms (cero HTTP roundtrip).\n")


def test_3_council_bugfix_and_parallel():
    print("=== TEST 3: Council Bugfix (deepseek-r1 local) + Secreto Groq + Debate Paralelo Live ===")
    council = MultiAgentCouncil(vault=MemoryVault())

    # Verificar fix crítico: deepseek-r1:8b local NO es modelo cloud
    assert council._is_cloud_model("deepseek-r1:8b") is False, "BUG: deepseek-r1:8b local detectado como cloud!"
    assert council._is_cloud_model("deepseek-coder:6.7b") is False
    assert council._is_cloud_model("llama3.2:3b") is False
    assert council._is_cloud_model("api:deepseek-chat") is True
    assert council._is_cloud_model("api:groq:openai/gpt-oss-120b") is True
    assert council._is_cloud_model("api:groq:qwen/qwen3.8-27b") is True
    print("  ✓ Bug deepseek-r1:8b corregido: local Ollama != Cloud API.")

    # Clave Groq desde f3nix_secrets.json
    key = council._get_cloud_api_key("groq")
    assert key and key.startswith("gsk_"), "MultiAgentCouncil no leyó groq_api_key desde f3nix_secrets.json"
    print("  ✓ MultiAgentCouncil lee f3nix_secrets.json automáticamente.")

    # Debate real EN PARALELO en modo bifurcado con Groq LPU (1 ronda = Sendero A || Sendero B -> Director 120B)
    council.set_turbo_mode(True)
    t0 = time.time()
    res = council.run_debate(
        topic="¿Conviene enfocarme 3 meses en monetizar ChoferPro (Camino A) o construir una nueva app desde cero (Camino B)?",
        models_per_role={
            "estratega": "api:groq:qwen/qwen3.8-27b",
            "critico": "api:groq:openai/gpt-oss-20b",
            "director": "api:groq:openai/gpt-oss-120b"
        },
        rounds=1,
        mode="bifurcado"
    )
    elapsed = time.time() - t0
    assert res.get("parallel_executed") is True, "No se ejecutó en paralelo!"
    assert len(res["turns"]) == 3, f"Esperados 3 turnos (A, B, Director), obtenidos {len(res['turns'])}"
    assert len(res["final_synthesis"]) > 80, "Síntesis final vacía o muy corta"
    assert "[Error" not in res["final_synthesis"], f"Error en síntesis: {res['final_synthesis'][:200]}"
    print(f"  ✓ Debate Bifurcado PARALELO completo (3 agentes Groq) en {elapsed:.2f}s!")
    print(f"  ✓ Extracto Director 120B: {res['final_synthesis'][:160].replace(chr(10), ' ')}...\n")


def test_4_live_self_critique_and_fast_chat():
    print("=== TEST 4: Live Velocidad Sub-Segundo + Auto-Crítica Silenciosa en 2 Pasadas ===")
    groq_key = load_local_groq_key()
    ai = AIEngine(groq_api_key=groq_key, local_only_mode=False, self_critique_enabled=True)

    # 4a. Chat ágil (Tier 1: gpt-oss-20b)
    t0 = time.time()
    chunks_fast = list(ai.chat_stream("Dame una regla práctica para dormir mejor hoy en 2 oraciones."))
    dt_fast = time.time() - t0
    meta_fast = [c for c in chunks_fast if c.get("type") == "meta"]
    text_fast = "".join(c.get("content", "") for c in chunks_fast if c.get("type") == "token")
    assert text_fast.strip(), "Chat ágil no generó respuesta"
    print(f"  ✓ Chat Ágil [{meta_fast[0]['brain']}] en {dt_fast:.2f}s: {text_fast[:120].replace(chr(10), ' ')}")

    # 4b. Consulta Constitucional Compleja con Auto-Crítica Silenciosa (2 Pasadas + RAG Constitucional)
    t0 = time.time()
    chunks_deep = list(ai.chat_stream(
        "Abogado del diablo: alguien que me traicionó gravemente en mi casa me pide perdón y quiere volver a ser amigos como antes. ¿Debería vengarme o volver?"
    ))
    dt_deep = time.time() - t0
    thoughts = [c for c in chunks_deep if c.get("type") == "thought_token"]
    meta_deep = [c for c in chunks_deep if c.get("type") == "meta"]
    text_deep = "".join(c.get("content", "") for c in chunks_deep if c.get("type") == "token")
    assert len(thoughts) >= 1, "Auto-Crítica Silenciosa no emitió pasos de verificación!"
    assert len(text_deep.strip()) > 100, "Respuesta auditada demasiado corta"
    assert "aquí tienes la versión mejorada" not in text_deep.lower(), "Fuga de meta-texto del auditor!"
    print(f"  ✓ Auto-Crítica 2 Pasadas [{meta_deep[0]['brain']}] en {dt_deep:.2f}s ({len(thoughts)} fases silenciosas)")
    print(f"  ✓ Extracto Constitucional: {text_deep[:180].replace(chr(10), ' ')}...\n")


def test_5_ui_privacy_switch_and_preset():
    print("=== TEST 5: Switch UI Híbrido/Solo Local y Preset Groq en F3NIX Studio ===")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)

    from ui.f3nix_studio import F3nixStudio
    from ui.floating_avatar import FloatingAvatar

    studio = F3nixStudio()
    emitted = []
    studio.local_only_mode_changed.connect(lambda v: emitted.append(v))

    studio.btn_privacy_toggle.setChecked(True)
    assert "Solo Local" in studio.btn_privacy_toggle.text()
    assert emitted == [True]

    studio.btn_privacy_toggle.setChecked(False)
    assert "Híbrido Groq" in studio.btn_privacy_toggle.text()
    assert emitted == [True, False]

    studio._equip_groq_council_preset()
    assert studio.combo_estratega.currentText() == "api:groq:qwen/qwen3.8-27b"
    assert studio.combo_critico.currentText() == "api:groq:openai/gpt-oss-120b"
    assert studio.combo_director.currentText() == "api:groq:openai/gpt-oss-120b"

    hud = FloatingAvatar()
    assert hasattr(hud, "local_only_toggled")
    hud.set_brain_badge("Groq 120B 🧠 + Crítica 🔎")
    assert hud.brain_badge_label.text() == "🔎"
    print("  ✓ Switch de Privacidad en Studio + Preset Groq + Insignias HUD validados al 100%.\n")


if __name__ == "__main__":
    print("\n================================================================")
    print("  🚀 TEST SUITE: PACK SALTO COGNITIVO + VELOCIDAD EXTREMA F3NIX")
    print("================================================================\n")
    test_1_constitutional_rag()
    test_2_hybrid_3speed_router_and_cache()
    test_3_council_bugfix_and_parallel()
    test_4_live_self_critique_and_fast_chat()
    test_5_ui_privacy_switch_and_preset()
    print("================================================================")
    print("  ✅ TODAS LAS PRUEBAS DEL PACK PASARON AL 100% CON ÉXITO!")
    print("================================================================")
