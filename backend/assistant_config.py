"""Public assistant identity; never contains credentials."""
import json
from pathlib import Path


def load_settings():
    installed = Path(__file__).with_name("assistant.json")
    source = Path(__file__).resolve().parents[1] / "config" / "assistant.json"
    data = json.loads((installed if installed.exists() else source).read_text(encoding="utf-8"))
    if not isinstance(data.get("name"), str) or not 1 <= len(data["name"]) <= 64:
        raise ValueError("Invalid assistant name")
    if not isinstance(data.get("wake_word"), str) or not data["wake_word"].isalpha():
        raise ValueError("Expected a single wake word")
    if not isinstance(data.get("wake_enabled"), bool):
        raise ValueError("Explicit wake_enabled boolean required")
    mode = data.get("activation_mode", "tv")
    if mode not in ("always", "tv", "button"):
        raise ValueError("Invalid activation mode")
    data["activation_mode"] = mode
    stable = data.get("wake_stable_seconds", 0.32)
    if type(stable) not in (int, float) or not 0.1 <= stable <= 1.0:
        raise ValueError("Invalid wake stability window")
    data["wake_stable_seconds"] = float(stable)
    confidence = data.get("wake_min_confidence", 0.9)
    if type(confidence) not in (int, float) or not 0.5 <= confidence <= 0.99:
        raise ValueError("Invalid wake confidence")
    data["wake_min_confidence"] = float(confidence)
    distractors = data.get("wake_distractors", True)
    if not isinstance(distractors, bool):
        raise ValueError("Explicit wake_distractors boolean required")
    data["wake_distractors"] = distractors
    # Un turno por llamada: responde breve y vuelve a la palabra clave. Solo se
    # queda escuchando si una orden necesita un dato o una confirmación.
    single_turn = data.get("single_turn", True)
    if not isinstance(single_turn, bool):
        raise ValueError("Explicit single_turn boolean required")
    data["single_turn"] = single_turn
    return data


SETTINGS = load_settings()
