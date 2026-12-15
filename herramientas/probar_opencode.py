"""
Prueba opencode (agente de programación de propósito general) como punto de comparación.

Sirve para ver qué aportan las herramientas de Text2SQL frente al mismo modelo usado como
agente general. Por indicación del asesor, opencode recibe solo el esquema en texto, como
Vanna: el DDL completo de la base, la pregunta (en BIRD, con su evidencia) y la petición de
escribir la consulta. No tiene herramientas (no puede leer archivos ni ejecutar SQL), así que
responde solo con lo que recibe.

Cómo se ejecuta:
- Se usa la línea de comandos de opencode (opencode run), en modo JSON, con el mismo modelo
  y la misma dirección del proveedor que las demás herramientas (LLM_PROVEEDOR y GROQ_MODEL
  en .env). El archivo de configuración se genera en data/opencode/opencode.json y no guarda
  la clave: opencode la lee de una variable de entorno que pone este script.
- Todas las herramientas de opencode quedan desactivadas ("tools": {"*": false}) y se le da
  un título a la sesión (--title) para que no gaste una llamada extra en generarlo.
- El texto se manda por la entrada estándar, porque el esquema de algunas bases de BIRD es
  demasiado largo para la línea de comandos de Windows.
- Tokens: opencode separa los de caché y los de razonamiento; aquí se suman para que se
  cuenten igual que en las demás herramientas (entrada = prompt_tokens y salida =
  completion_tokens de la API).

Instalación (una vez): necesita Node.js.
  npm install -g opencode-ai

Uso (desde la carpeta del proyecto, con el entorno activado):
  python herramientas/probar_opencode.py --grupos G1
  python herramientas/probar_opencode.py            # las 80 consultas (ronda 1)
  python herramientas/probar_opencode.py --ronda 2
"""
import argparse
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

CARPETA = os.path.join(comun.RAIZ, "data", "opencode")
PROVEEDOR = "llm"  # nombre del proveedor dentro de la configuración de opencode
VARIABLE_CLAVE = "TEXT2SQL_LLM_API_KEY"
TIEMPO_MAXIMO = 600  # segundos por consulta

INSTRUCCION = ("Database schema (SQLite):\n\n{esquema}\n\nQuestion: {pregunta}\n\n"
               "Write a SQLite query that answers the question. "
               "Reply with only the SQL query.")


class Uso:
    """Llamadas y tokens de una consulta, leídos de los eventos JSON de opencode."""

    def __init__(self):
        self.reiniciar()

    def reiniciar(self):
        self.llamadas = self.entrada = self.salida = 0


def escribir_configuracion(modelo, url, temperatura=None):
    os.makedirs(CARPETA, exist_ok=True)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {PROVEEDOR: {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Mismo proveedor que las demás herramientas",
            "options": {"baseURL": url, "apiKey": "{env:" + VARIABLE_CLAVE + "}"},
            "models": {modelo: {}},
        }},
        "model": f"{PROVEEDOR}/{modelo}",
        "small_model": f"{PROVEEDOR}/{modelo}",
        "tools": {"*": False},
        "share": "disabled",
        "autoupdate": False,
    }
    # Si se especifica temperatura, agregarla a la configuración del modelo
    if temperatura is not None:
        # Asegurarse de que la entrada del modelo exista
        if modelo not in config["provider"][PROVEEDOR]["models"]:
            config["provider"][PROVEEDOR]["models"][modelo] = {}
        # Indicador de que el modelo admite temperatura
        config["provider"][PROVEEDOR]["models"][modelo]["temperature"] = True
        # Configuración del agente con temperatura
        config["agent"] = {"build": {"temperature": temperatura}}
    ruta = os.path.join(CARPETA, "opencode.json")
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    return ruta


def leer_eventos(salida, uso):
    """Texto de la respuesta y errores, a partir de las líneas JSON de opencode run."""
    textos, errores = [], []
    for linea in salida.splitlines():
        linea = linea.strip()
        if not linea.startswith("{"):
            continue
        try:
            evento = json.loads(linea)
        except json.JSONDecodeError:
            continue
        parte = evento.get("part") or {}
        if evento.get("type") == "text" and parte.get("text"):
            textos.append(parte["text"])
        elif evento.get("type") == "step_finish":
            t = parte.get("tokens") or {}
            cache = t.get("cache") or {}
            uso.llamadas += 1
            uso.entrada += (t.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0)
            uso.salida += (t.get("output") or 0) + (t.get("reasoning") or 0)
        elif evento.get("type") == "error" or "error" in evento:
            errores.append(json.dumps(evento.get("error", evento), ensure_ascii=False)[:500])
    return "\n".join(textos), errores


def main():
    p = argparse.ArgumentParser()
    comun.agregar_opciones(p)
    p.add_argument("--temperatura", type=float, help="Fija la temperatura del modelo (e.g., 0)")
    args = p.parse_args()
    global CARPETA
    if args.temperatura is not None:
        suffix = f"{args.temperatura:g}"
        herramienta_nombre = f"opencode_t{suffix}"
        CARPETA = os.path.join(comun.RAIZ, "data", herramienta_nombre)
    else:
        herramienta_nombre = "opencode"
        CARPETA = os.path.join(comun.RAIZ, "data", "opencode")
    clave, modelo, url = comun.configuracion()
    ejecutable = shutil.which("opencode")
    if not ejecutable:
        sys.exit("No se encontró opencode. Instálalo con: npm install -g opencode-ai")
    ruta_config = escribir_configuracion(modelo, url, temperatura=args.temperatura)
    entorno = {**os.environ, VARIABLE_CLAVE: clave, "OPENCODE_CONFIG": ruta_config}
    uso = Uso()
    esquemas = {}

    def preparar(ruta):
        esquemas[ruta] = "\n\n".join(comun.esquema_ddl(ruta))

    def generar(fila, ruta):
        texto = INSTRUCCION.format(esquema=esquemas[ruta], pregunta=comun.pregunta_completa(fila))
        proceso = subprocess.run(
            [ejecutable, "run", "--pure", "--format", "json", "--title", str(fila["id"]),
             "--model", f"{PROVEEDOR}/{modelo}"],
            input=texto.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=CARPETA, env=entorno, timeout=TIEMPO_MAXIMO)
        salida = proceso.stdout.decode("utf-8", errors="replace")
        respuesta, errores = leer_eventos(salida, uso)
        if respuesta.strip():
            return respuesta
        detalle = " | ".join(errores) or proceso.stderr.decode("utf-8", errors="replace")[-500:]
        if any(s in detalle.lower() for s in ("rate limit", "429", "503", "overloaded")):
            if "per day" in detalle.lower() or "tpd" in detalle.lower():
                comun.CUOTA["agotada"] = True
            raise comun.ServicioNoDisponible(detalle[:300])
        raise RuntimeError(detalle[:300] or f"opencode terminó con código {proceso.returncode} sin respuesta")

    generar.uso = uso
    comun.probar(herramienta_nombre, generar, args.grupos, preparar, maximo=args.max,
                 repetir=args.repetir, ids=args.ids, ronda=args.ronda)


if __name__ == "__main__":
    main()
