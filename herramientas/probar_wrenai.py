"""
Prueba WrenAI con las consultas de la muestra.

La versión actual de WrenAI (wrenai 0.18) no genera SQL por sí misma: es una capa semántica
(MDL) que un agente usa para conocer el esquema y ejecutar el SQL. Aquí se usa su integración
oficial con LangChain (wren-langchain): un agente de LangChain con las herramientas y el
system prompt de WrenToolkit (wren_list_models, wren_dry_plan, wren_query), y el mismo LLM
que las demás herramientas.

Preparación por base de datos (automática, en data/wren/<benchmark>/<db_id>/, que no se
sube a GitHub):
1. La base SQLite se copia a un archivo DuckDB, porque WrenAI no se conecta a SQLite.
2. Se genera el MDL con las tablas, columnas, llaves primarias y llaves foráneas
   (relaciones). Sin descripciones ni reglas de negocio: el agente recibe la misma
   información que las demás herramientas.
No se usa la memoria de Wren (búsqueda semántica del esquema), que pide descargar un modelo
de embeddings: con esquemas de este tamaño, wren_list_models ya le da al agente todo el
esquema.

Calificación: el SQL final del agente (su última consulta con wren_query sin error) se ejecuta
con WrenAI y sus filas se comparan con las del SQL correcto ejecutado en SQLite.

Ablaciones (--sin): se quita una parte y lo demás queda igual. Cada variante guarda sus
resultados aparte (wrenai_sin_<parte>.csv):
  --sin dry_plan     el agente no recibe la herramienta wren_dry_plan (planear y validar el SQL
                     sin ejecutarlo). El system prompt de WrenToolkit se arma con la lista de
                     herramientas, así que también desaparece el paso de dry_plan.
  --sin relaciones   el MDL se genera sin relaciones (llaves foráneas): el agente ve las mismas
                     tablas y columnas, pero no cómo se unen. Se guarda en otro proyecto
                     (data/wren/sin_relaciones/...) que usa la misma copia DuckDB.

Uso (desde la carpeta del proyecto, con el entorno activado):
  python -m pip install wrenai wren-langchain langchain langchain-openai duckdb
  python herramientas/probar_wrenai.py --grupos G1
  python herramientas/probar_wrenai.py --max 20   # sigue donde se quedó; 20 consultas nuevas
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import warnings
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

warnings.filterwarnings("ignore", message="Arrow output")
CARPETA_WREN = os.path.join(comun.RAIZ, "data", "wren")
LIMITE_PASOS = 25  # pasos máximos del agente (llamadas al LLM + herramientas)
ABLACIONES = ["dry_plan", "relaciones"]


# ---------- Preparación de cada base ----------

def tablas_de(con):
    return [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def tipos_uniformes(df):
    """SQLite deja mezclar tipos en una columna (p. ej. números y '' en wta_1); DuckDB no.

    Si una columna mezcla números con textos vacíos, los vacíos pasan a NULL y queda numérica.
    Si mezcla números con otros textos, toda la columna queda como texto."""
    import pandas as pd
    for col in df.columns:
        if df[col].dtype != object:
            continue
        valores = df[col].dropna()
        tipos = {type(v) for v in valores}
        if len(tipos) <= 1:
            continue
        sin_vacios = valores[~valores.map(lambda v: isinstance(v, str) and v.strip() == "")]
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in sin_vacios):
            numeros = pd.to_numeric(df[col].map(
                lambda v: None if isinstance(v, str) and v.strip() == "" else v))
            if all(isinstance(v, int) for v in sin_vacios):
                numeros = numeros.astype("Int64")  # enteros con NULL, sin pasar a decimales
            df[col] = numeros
        else:
            df[col] = df[col].map(lambda v: None if v is None else str(v))
    return df


def a_duckdb(ruta_sqlite, ruta_duckdb):
    """Copia todas las tablas de la base SQLite a un archivo DuckDB."""
    import duckdb
    import pandas as pd
    if os.path.exists(ruta_duckdb):
        return
    print(f"  Copiando {os.path.basename(ruta_sqlite)} a DuckDB para WrenAI (solo la primera vez)...")
    os.makedirs(os.path.dirname(ruta_duckdb), exist_ok=True)
    temporal = ruta_duckdb + ".tmp"
    if os.path.exists(temporal):
        os.remove(temporal)
    origen = sqlite3.connect(f"file:{ruta_sqlite}?mode=ro", uri=True)
    origen.text_factory = lambda b: b.decode("utf-8", errors="replace")
    destino = duckdb.connect(temporal)
    for tabla in tablas_de(origen):
        df = pd.read_sql_query(f'SELECT * FROM "{tabla}"', origen)
        df = tipos_uniformes(df)
        destino.register("df_temporal", df)
        destino.execute(f'CREATE TABLE "{tabla}" AS SELECT * FROM df_temporal')
        destino.unregister("df_temporal")
    destino.close()
    origen.close()
    os.replace(temporal, ruta_duckdb)


def construir_mdl(ruta_sqlite, ruta_duckdb, db_id, relaciones_mdl=True):
    """MDL de Wren a partir del esquema: modelos, columnas, llaves y relaciones.

    Con relaciones_mdl=False (ablación) el MDL queda igual pero sin relaciones."""
    import duckdb
    origen = sqlite3.connect(f"file:{ruta_sqlite}?mode=ro", uri=True)
    destino = duckdb.connect(ruta_duckdb, read_only=True)
    tablas = tablas_de(origen)
    modelos, relaciones, nombres = [], [], set()
    for tabla in tablas:
        tipos = {r[0]: r[1] for r in destino.execute(f'DESCRIBE "{tabla}"').fetchall()}
        info = origen.execute(f'PRAGMA table_info("{tabla}")').fetchall()
        pks = [r[1] for r in info if r[5]]
        modelo = {"name": tabla,
                  "tableReference": {"catalog": db_id, "schema": "main", "table": tabla},
                  "columns": [{"name": r[1], "type": tipos.get(r[1], "VARCHAR"),
                               "isCalculated": False, "notNull": False, "properties": {}}
                              for r in info],
                  "properties": {}}
        if len(pks) == 1:
            modelo["primaryKey"] = pks[0]
        modelos.append(modelo)
        for fk in origen.execute(f'PRAGMA foreign_key_list("{tabla}")').fetchall():
            otra, col, col_otra = fk[2], fk[3], fk[4]
            otra = next((t for t in tablas if t.lower() == otra.lower()), None)
            if not otra or not col_otra or otra == tabla:
                continue
            nombre = re.sub(r"\W", "_", f"{tabla}_{col}_{otra}")
            while nombre in nombres:
                nombre += "_"
            nombres.add(nombre)
            relaciones.append({"name": nombre, "models": [tabla, otra], "joinType": "MANY_TO_ONE",
                               "condition": f'"{tabla}"."{col}" = "{otra}"."{col_otra}"'})
    origen.close()
    destino.close()
    if not relaciones_mdl:
        relaciones = []
    return {"catalog": "wren", "schema": "public", "dataSource": "duckdb",
            "models": modelos, "relationships": relaciones, "views": []}


class Conexion:
    """Conexión de Wren a la carpeta con el archivo DuckDB (en lugar de un perfil global)."""

    def __init__(self, carpeta):
        self.carpeta = carpeta

    def datasource(self):
        return "duckdb"

    def connection_info(self):
        return {"url": self.carpeta, "format": "duckdb"}


def preparar_toolkit(ruta_sqlite, relaciones_mdl=True):
    from wren_langchain import WrenToolkit
    from wren_langchain._providers.mdl_source import ProjectMDLSource
    from wren_langchain._providers.memory import NoopMemoryProvider
    db_id = os.path.splitext(os.path.basename(ruta_sqlite))[0]
    benchmark = os.path.basename(os.path.dirname(os.path.dirname(ruta_sqlite)))
    datos = Path(CARPETA_WREN, benchmark, db_id, "datos").resolve()
    ruta_duckdb = datos / f"{db_id}.duckdb"
    a_duckdb(ruta_sqlite, str(ruta_duckdb))
    # El proyecto (MDL) de la ablación sin relaciones va en otra carpeta, para no pisar el
    # de la prueba completa; los datos DuckDB son los mismos.
    raiz = CARPETA_WREN if relaciones_mdl else os.path.join(CARPETA_WREN, "sin_relaciones")
    carpeta = Path(raiz, benchmark, db_id).resolve()
    (carpeta / "target").mkdir(parents=True, exist_ok=True)
    (carpeta / "target" / "mdl.json").write_text(
        json.dumps(construir_mdl(ruta_sqlite, str(ruta_duckdb), db_id, relaciones_mdl), indent=1),
        encoding="utf-8")
    (carpeta / "wren_project.yml").write_text(
        f"schema_version: 3\nname: {db_id}\ncatalog: wren\nschema: public\ndata_source: duckdb\n",
        encoding="utf-8")
    return WrenToolkit(project_path=carpeta, mdl_source=ProjectMDLSource(project_path=carpeta),
                       connection_provider=Conexion(str(datos)),
                       memory_provider=NoopMemoryProvider())


# ---------- Agente ----------

class _Crudo:
    """Imita client.with_raw_response.create(...).parse() que usa langchain-openai."""

    def __init__(self, create):
        self._create = create

    def create(self, **kwargs):
        respuesta = self._create(**kwargs)
        return type("Crudo", (), {"parse": lambda _self: respuesta, "headers": {}})()


class ClienteContado:
    """Pasa las llamadas de LangChain por el cliente de comun.py: mismo conteo de tokens,
    misma pausa entre llamadas y mismos reintentos que en las demás herramientas."""

    def __init__(self, completions):
        self.create = completions.create
        self.with_raw_response = _Crudo(completions.create)


def crear_modelo():
    from langchain_openai import ChatOpenAI
    cliente, modelo, uso = comun.cliente_gemini()
    clave, _, url = comun.configuracion()
    llm = ChatOpenAI(model=modelo, api_key=clave, base_url=url, temperature=0, max_retries=0)
    llm.client = ClienteContado(cliente.chat.completions)
    return llm, uso


def sql_final(mensajes):
    """Última consulta de wren_query que se ejecutó sin error."""
    respuestas = {m.tool_call_id: m for m in mensajes if type(m).__name__ == "ToolMessage"}
    final = ""
    for m in mensajes:
        for llamada in getattr(m, "tool_calls", None) or []:
            if llamada["name"] != "wren_query":
                continue
            respuesta = respuestas.get(llamada["id"])
            if respuesta is None or getattr(respuesta, "status", "") == "error":
                continue
            texto = str(respuesta.content)
            if re.search(r"""["']ok["']\s*:\s*(true|True)""", texto):
                final = llamada["args"].get("sql", "")
    return final


def guardar_conversacion(id_consulta, mensajes):
    """Si el agente no dejó SQL, guarda su conversación y muestra el primer error de WrenAI.

    Queda en data/wren/conversaciones/<id>.txt (no se sube a GitHub)."""
    carpeta = os.path.join(CARPETA_WREN, "conversaciones")
    os.makedirs(carpeta, exist_ok=True)
    lineas, primer_error = [], ""
    for m in mensajes:
        tipo = type(m).__name__
        lineas.append(f"===== {tipo} {getattr(m, 'name', '') or ''}")
        for llamada in getattr(m, "tool_calls", None) or []:
            lineas.append(f"-> {llamada['name']}({json.dumps(llamada['args'], ensure_ascii=False)})")
        texto = str(m.content)
        lineas.append(texto[:4000])
        es_error = tipo == "ToolMessage" and (
            getattr(m, "status", "") == "error" or re.search(r"""["']ok["']\s*:\s*(false|False)""", texto))
        if es_error and not primer_error:
            primer_error = f"{getattr(m, 'name', '')}: {texto[:400]}"
    with open(os.path.join(carpeta, f"{id_consulta}.txt"), "w", encoding="utf-8") as archivo:
        archivo.write("\n".join(lineas))
    llamadas = [l["name"] for m in mensajes for l in (getattr(m, "tool_calls", None) or [])]
    print(f"    Herramientas que llamó el agente: {', '.join(llamadas) or 'ninguna'}")
    if primer_error:
        print(f"    Primer error de WrenAI: {primer_error}")
    else:
        print(f"    Última respuesta del agente: {str(mensajes[-1].content)[:300]}")


def reemplazar_ormsgpack_si_esta_bloqueado():
    """En Windows, el Control de aplicaciones puede bloquear la DLL de ormsgpack.

    LangGraph (debajo de create_agent) importa ormsgpack al arrancar, pero solo lo usa para
    guardar checkpoints del agente, y aquí no se usan. Si no se puede cargar, se registra un
    módulo de reemplazo; si algo intentara usarlo, falla con un mensaje claro.
    """
    try:
        import ormsgpack  # noqa: F401
        return
    except ImportError as e:
        motivo = e

    import types

    def no_disponible(*args, **kwargs):
        raise RuntimeError(f"ormsgpack no se pudo cargar en este equipo ({motivo})")

    class Ext:
        def __init__(self, code, data):
            self.code, self.data = code, data

    modulo = types.ModuleType("ormsgpack")
    modulo.Ext = Ext
    modulo.MsgpackEncodeError = type("MsgpackEncodeError", (TypeError,), {})
    modulo.MsgpackDecodeError = type("MsgpackDecodeError", (ValueError,), {})
    modulo.packb = modulo.unpackb = no_disponible
    # Las constantes OPT_* solo se usan al serializar; cualquier nombre que falte da 0.
    modulo.__getattr__ = lambda nombre: 0 if nombre.startswith("OPT_") else no_disponible()
    sys.modules["ormsgpack"] = modulo
    print("Aviso: Windows bloqueó ormsgpack; se usa un reemplazo (no afecta la prueba: "
          "solo sirve para guardar checkpoints, que aquí no se usan).\n")


def reemplazar_opendal_si_esta_bloqueado():
    """En Windows, el Control de aplicaciones puede bloquear la DLL de opendal.

    El conector DuckDB de WrenAI solo usa opendal para listar los archivos .duckdb de una
    carpeta local (Operator("fs", root=...).list y .stat). Si no se puede cargar, se registra
    un reemplazo en Python puro que hace lo mismo con os.
    """
    try:
        import opendal  # noqa: F401
        return
    except ImportError:
        pass

    import types

    class Modo:
        def __init__(self, es_carpeta):
            self._carpeta = es_carpeta

        def is_dir(self):
            return self._carpeta

        def is_file(self):
            return not self._carpeta

    class Entrada:
        def __init__(self, ruta):
            self.path = ruta

    class Metadatos:
        def __init__(self, es_carpeta):
            self.mode = Modo(es_carpeta)
            self.is_dir = es_carpeta

    class Operator:
        def __init__(self, esquema, root="/", **_):
            if esquema != "fs":
                raise RuntimeError(f"opendal no se pudo cargar; el reemplazo solo maneja 'fs', no '{esquema}'")
            self.raiz = root

        def _local(self, ruta):
            return os.path.join(self.raiz, ruta.lstrip("/"))

        def list(self, ruta="/"):
            carpeta = self._local(ruta)
            for nombre in sorted(os.listdir(carpeta)):
                es_carpeta = os.path.isdir(os.path.join(carpeta, nombre))
                yield Entrada(ruta.lstrip("/") + nombre + ("/" if es_carpeta else ""))

        def stat(self, ruta):
            return Metadatos(os.path.isdir(self._local(ruta)))

    modulo = types.ModuleType("opendal")
    modulo.Operator = Operator
    sys.modules["opendal"] = modulo
    print("Aviso: Windows bloqueó opendal; se usa un reemplazo (solo lista los archivos "
          ".duckdb de la carpeta local, igual que el original).\n")


def main():
    p = argparse.ArgumentParser()
    comun.agregar_opciones(p)
    p.add_argument("--sin", choices=ABLACIONES,
                   help="Ablación: quita esta parte (los resultados se guardan aparte)")
    args = p.parse_args()
    reemplazar_ormsgpack_si_esta_bloqueado()
    reemplazar_opendal_si_esta_bloqueado()
    from langchain.agents import create_agent

    llm, uso = crear_modelo()
    estado = {}

    def preparar(ruta):
        toolkit = preparar_toolkit(ruta, relaciones_mdl=args.sin != "relaciones")
        herramientas = toolkit.get_tools(include_memory_write=False)
        if args.sin == "dry_plan":
            herramientas = [h for h in herramientas if h.name != "wren_dry_plan"]
        # Se guarda por base: varias consultas de grupos distintos usan la misma base.
        estado[ruta] = toolkit, create_agent(model=llm, tools=herramientas,
                                        system_prompt=toolkit.system_prompt(tools=herramientas))

    def generar(fila, ruta):
        respuesta = estado[ruta][1].invoke(
            {"messages": [{"role": "user", "content": comun.pregunta_completa(fila)}]},
            {"recursion_limit": LIMITE_PASOS})
        sql = sql_final(respuesta["messages"])
        if not sql:
            guardar_conversacion(fila["id"], respuesta["messages"])
        return sql

    def ejecutar_con_wren(ruta, sql):
        tabla = estado[ruta][0].query(sql)
        return list(zip(*[columna.to_pylist() for columna in tabla.columns]))

    generar.uso = uso
    nombre = "WrenAI" + (f" sin_{args.sin}" if args.sin else "")
    comun.probar(nombre, generar, args.grupos, preparar, ejecutor=ejecutar_con_wren, maximo=args.max, repetir=args.repetir, ids=args.ids,
                 ronda=args.ronda)


if __name__ == "__main__":
    main()
