"""
Prueba MAC-SQL (agentes: Selector, Decomposer y Refiner) con las consultas de la muestra.

Se usa el código original de MAC-SQL sin modificarlo. Lo único que se cambia, desde
este script, es la función que llama al LLM (core.llm.api_func), para que use el LLM elegido en .env (Gemini o Groq)
en lugar de Azure OpenAI; se mantiene la temperatura de 0.1 de MAC-SQL. La pregunta y
la evidencia de BIRD se pasan por separado, como espera MAC-SQL.

La primera vez se descarga el código de MAC-SQL en herramientas/externas/MAC-SQL
(versión fija, commit 31a9df5), que no se sube a GitHub.

Ablaciones (--sin): se quita un agente y todo lo demás queda igual. Cada variante guarda sus
resultados aparte (mac-sql_sin_<agente>.csv). Las tres usan interruptores que el propio código
de MAC-SQL trae para sus ablaciones:
  --sin selector     ChatManager(without_selector=True): el Selector no poda el esquema y el
                     Decomposer recibe el esquema completo (con sus descripciones y valores de
                     ejemplo, igual que cuando la base es pequeña y no se poda).
  --sin decomposer   en lugar del prompt de descomposición en subpreguntas (CoT), el
                     Decomposer usa zeroshot_template de core/const.py, como en el bloque
                     "## Without decompose" que MAC-SQL deja comentado en Decomposer.talk.
  --sin refiner      el Refiner ejecuta la consulta pero nunca la corrige: _is_need_refine
                     devuelve False, como la línea "# is_need = False" de Refiner.talk.

Uso (desde la carpeta del proyecto, con el entorno activado):
  pip install openai pandas python-dotenv func_timeout sqlparse tiktoken nltk tqdm
  python herramientas/probar_macsql.py --grupos G1
  python herramientas/probar_macsql.py --max 20   # sigue donde se quedó; 20 consultas nuevas
  python herramientas/probar_macsql.py --sin refiner --ronda 1
"""
import argparse
import contextlib
import io
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

REPO = "https://github.com/wbbeyourself/MAC-SQL"
COMMIT = "31a9df5e0d520be4769be57a4b9022e5e34a14f4"
CARPETA = os.path.join(comun.RAIZ, "herramientas", "externas", "MAC-SQL")
ABLACIONES = ["selector", "decomposer", "refiner"]


def obtener_codigo():
    if not os.path.exists(os.path.join(CARPETA, "core", "agents.py")):
        print("Descargando el código de MAC-SQL...")
        subprocess.run(["git", "clone", "-q", REPO, CARPETA], check=True)
        subprocess.run(["git", "-C", CARPETA, "checkout", "-q", COMMIT], check=True)
    sys.path.insert(0, CARPETA)


def quitar_decomposer(agents):
    """Decomposer sin descomposición: mismo flujo, pero con zeroshot_template.

    Es el bloque "## Without decompose" que MAC-SQL deja comentado en Decomposer.talk,
    con las mismas entradas que el prompt normal (pregunta, evidencia y esquema)."""
    def talk(self, message):
        if message['send_to'] != self.name:
            return
        self._message = message
        prompt = agents.zeroshot_template.format(
            query=message.get('query'), evidence=message.get('evidence'),
            desc_str=message.get('desc_str'), fk_str=message.get('fk_str'))
        reply = agents.LLM_API_FUC(prompt, **agents.extract_world_info(self._message)).strip()
        try:
            res = agents.parse_sql_from_string(reply)
        except Exception as e:
            res = f'error: {str(e)}'
        message['final_sql'] = res
        message['qa_pairs'] = reply
        message['fixed'] = False
        message['send_to'] = agents.REFINER_NAME
    agents.Decomposer.talk = talk


def quitar_refiner(agents):
    """El Refiner ejecuta la consulta, pero nunca pide corregirla (# is_need = False)."""
    agents.Refiner._is_need_refine = lambda self, exec_result: False


def main():
    p = argparse.ArgumentParser()
    comun.agregar_opciones(p)
    p.add_argument("--sin", choices=ABLACIONES,
                   help="Ablación: quita este agente (los resultados se guardan aparte)")
    args = p.parse_args()
    cliente, modelo, uso = comun.cliente_gemini()
    obtener_codigo()
    os.chdir(comun.RAIZ)  # MAC-SQL trabaja con rutas relativas

    from core import agents, llm
    from core.chat_manager import ChatManager
    from core.const import SYSTEM_NAME
    if args.sin == "decomposer":
        quitar_decomposer(agents)
    elif args.sin == "refiner":
        quitar_refiner(agents)

    # MAC-SQL ya reintenta cada llamada 5 veces (esperando 20 s), así que aquí no se
    # reintenta: cada reintento gasta cuota.
    comun.ESPERAS[:] = []
    sin_servicio = {"ocurrio": False}

    def api_func(prompt):  # reemplaza la llamada a Azure OpenAI de MAC-SQL
        try:
            r = cliente.chat.completions.create(
                model=modelo, messages=[{"role": "user", "content": prompt}], temperature=0.1)
        except comun.ServicioNoDisponible:
            sin_servicio["ocurrio"] = True
            raise
        return (r.choices[0].message.content or "").strip(), \
            r.usage.prompt_tokens if r.usage else 0, r.usage.completion_tokens if r.usage else 0

    llm.api_func = api_func
    # Si se agotó la cuota diaria, que MAC-SQL no espere 20 s entre sus reintentos
    import time as _time
    import types
    llm.time = types.SimpleNamespace(
        time=_time.time,
        sleep=lambda s: None if comun.CUOTA["agotada"] else _time.sleep(s))
    llm.MODEL_NAME = modelo
    gestores = {}

    def preparar(ruta):
        benchmark = os.path.basename(os.path.dirname(os.path.dirname(ruta)))
        if benchmark not in gestores:
            datos = os.path.relpath(os.path.join(comun.BASES, benchmark))
            tablas = os.path.join(datos, "tables.json")
            if not os.path.exists(tablas):
                sys.exit(f"Falta {tablas}. Vuelve a correr: python herramientas/descargar_bases.py")
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    gestores[benchmark] = ChatManager(
                        data_path=datos, tables_json_path=tablas,
                        log_path=os.path.join("resultados", "herramientas", "logs_macsql", "log.txt"),
                        model_name=modelo, dataset_name=benchmark, lazy=True,
                        without_selector=args.sin == "selector")
            except Exception:  # MAC-SQL prueba la conexión al iniciar
                gestores[benchmark] = None

    def generar(fila, ruta):
        mensaje = {"idx": fila["id"], "db_id": fila["db_id"], "query": fila["pregunta"],
                   "evidence": fila["evidencia"], "extracted_schema": {},
                   "ground_truth": "", "difficulty": "", "send_to": SYSTEM_NAME}
        if gestores[fila["benchmark"]] is None:
            raise comun.ServicioNoDisponible("MAC-SQL no pudo conectarse al LLM al iniciar")
        sin_servicio["ocurrio"] = False
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                gestores[fila["benchmark"]].start(mensaje)
        except Exception:
            if sin_servicio["ocurrio"]:
                raise comun.ServicioNoDisponible("el LLM no respondió durante MAC-SQL")
            raise
        sql = mensaje.get("pred") or mensaje.get("final_sql") or ""
        if not sql and sin_servicio["ocurrio"]:
            raise comun.ServicioNoDisponible("el LLM no respondió durante MAC-SQL")
        return sql

    generar.uso = uso
    nombre = "MAC-SQL" + (f" sin_{args.sin}" if args.sin else "")
    comun.probar(nombre, generar, args.grupos, preparar, maximo=args.max, repetir=args.repetir, ids=args.ids,
                 ronda=args.ronda)


if __name__ == "__main__":
    main()
