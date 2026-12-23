"""Comprueba, sin gastar tokens, que cada ablación quita solo la fase que dice.

Usa un LLM falso que reconoce cada prompt por su texto y devuelve una respuesta fija, y una
base SQLite pequeña creada en una carpeta temporal (3 tablas y 41 columnas, para que el
Selector de MAC-SQL sí pode). Para cada variante imprime qué etapas llamaron al LLM y qué SQL
salió, y comprueba que sea lo esperado:

  MAC-SQL     completa: selector, decomposer, refiner
              sin selector: no hay llamada al Selector y el esquema no se poda
              sin decomposer: la generación usa zeroshot_template (sin subpreguntas)
              sin refiner: no hay llamada al Refiner y queda el SQL del Decomposer
  DIN-SQL     completa: enlace, clasificación, generación y autocorrección
              sin enlace: no hay llamada de enlace y las demás reciben "Schema_links: []"
              sin clasificación: no hay llamada de clasificación y se usa el prompt NON-NESTED
              sin autocorrección: no hay llamada de autocorrección y queda el SQL generado
  WrenAI      sin dry_plan: el agente no tiene wren_dry_plan y el prompt no lo menciona
              sin relaciones: el MDL no tiene relaciones, está en otra carpeta y un JOIN
              explícito da el mismo resultado que con relaciones
              (solo si wren-langchain está instalado)

Uso (desde la carpeta del proyecto, con el entorno activado):
  python herramientas/verificar_ablaciones.py
"""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

FALLOS = []


def comprobar(condicion, texto):
    print(f"    [{'ok' if condicion else 'FALLA'}] {texto}")
    if not condicion:
        FALLOS.append(texto)


def crear_base(carpeta):
    """Base 'tienda' (cliente, pedido, producto) y su tables.json al estilo de Spider."""
    os.makedirs(os.path.join(carpeta, "tienda"), exist_ok=True)
    ruta = os.path.join(carpeta, "tienda", "tienda.sqlite")
    con = sqlite3.connect(ruta)
    extra = lambda letra: ", ".join(f"{letra}{i} TEXT" for i in range(12))  # noqa: E731
    con.execute(f"CREATE TABLE cliente (id INTEGER PRIMARY KEY, nombre TEXT, {extra('c')})")
    con.execute("CREATE TABLE pedido (id INTEGER PRIMARY KEY, cliente_id INTEGER REFERENCES "
                f"cliente(id), total REAL, {extra('p')})")
    con.execute(f"CREATE TABLE producto (id INTEGER PRIMARY KEY, nombre TEXT, {extra('q')})")
    con.execute("INSERT INTO cliente (id, nombre) VALUES (1, 'Ana'), (2, 'Luis')")
    con.execute("INSERT INTO pedido (id, cliente_id, total) VALUES (1, 1, 10), (2, 1, 5), (3, 2, 7)")
    con.commit()
    tablas = ["cliente", "pedido", "producto"]
    columnas = [[-1, "*"]]
    for i, t in enumerate(tablas):
        columnas += [[i, r[1]] for r in con.execute(f"PRAGMA table_info({t})")]
    con.close()
    indice = lambda t, c: columnas.index([tablas.index(t), c])  # noqa: E731
    tienda = {"db_id": "tienda", "table_names_original": tablas, "table_names": tablas,
              "column_names_original": columnas, "column_names": columnas,
              "column_types": ["text"] * len(columnas),
              "primary_keys": [indice(t, "id") for t in tablas],
              "foreign_keys": [[indice("pedido", "cliente_id"), indice("cliente", "id")]]}
    # DIN-SQL siempre incluye en sus prompts la base college_2 de sus ejemplos
    college = {"db_id": "college_2", "table_names_original": ["dept"], "table_names": ["dept"],
               "column_names_original": [[-1, "*"], [0, "name"]],
               "column_names": [[-1, "*"], [0, "name"]], "column_types": ["text", "text"],
               "primary_keys": [1], "foreign_keys": []}
    json.dump([tienda], open(os.path.join(carpeta, "tables.json"), "w"))
    json.dump([tienda, college], open(os.path.join(carpeta, "tables_din.json"), "w"))
    return ruta


# ---------------- MAC-SQL ----------------

def verificar_macsql(carpeta):
    import probar_macsql as pm
    pm.obtener_codigo()

    def etapa(p):
        if "experienced and professional database administrator" in p:
            return "selector"
        if "When executing SQL below, some errors occurred" in p:
            return "refiner"
        if "Sub question" in p:
            return "decomposer"
        if "You can write answer in script blocks" in p:
            return "zeroshot"
        return "otro"

    respuestas = {
        "selector": "```json\n" + json.dumps({"cliente": "keep_all", "pedido": "keep_all",
                                              "producto": "drop_all"}) + "\n```",
        "refiner": "```sql\nSELECT nombre FROM cliente\n```",
        "otro": "hola",
    }
    sql_generado = "SELECT nombre FROM cliente WHERE id = 99"  # sin filas: activa el Refiner (BIRD)

    def correr(sin):
        for modulo in [m for m in sys.modules if m == "core" or m.startswith("core.")]:
            del sys.modules[modulo]
        with contextlib.redirect_stdout(io.StringIO()):
            from core import agents, llm
            from core.chat_manager import ChatManager
            from core.const import SYSTEM_NAME
        llamadas = []

        def api(prompt):
            e = etapa(prompt)
            llamadas.append(e)
            return respuestas.get(e, f"```sql\n{sql_generado}\n```"), 0, 0
        llm.api_func = api
        if sin == "decomposer":
            pm.quitar_decomposer(agents)
        elif sin == "refiner":
            pm.quitar_refiner(agents)
        actual = os.getcwd()
        os.chdir(carpeta)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                gestor = ChatManager(data_path=".", tables_json_path="tables.json",
                                     log_path=os.path.join("log", "log.txt"), model_name="falso",
                                     dataset_name="bird", lazy=True,
                                     without_selector=sin == "selector")
                llamadas.clear()  # quita la llamada de prueba de conexión
                mensaje = {"idx": 1, "db_id": "tienda", "query": "Nombre de los clientes",
                           "evidence": "", "extracted_schema": {}, "ground_truth": "",
                           "difficulty": "", "send_to": SYSTEM_NAME}
                gestor.start(mensaje)
        finally:
            os.chdir(actual)
        return llamadas, mensaje

    print("MAC-SQL")
    base_llamadas, base = correr(None)
    print(f"  completa: {base_llamadas} -> {base['pred']}")
    comprobar(base_llamadas == ["selector", "decomposer", "refiner"], "llama a los 3 agentes")
    comprobar(base["pruned"], "el Selector poda el esquema")
    for sin in pm.ABLACIONES:
        llamadas, m = correr(sin)
        print(f"  sin {sin}: {llamadas} -> {m['pred']}")
        if sin == "selector":
            comprobar(llamadas == ["decomposer", "refiner"] and not m["pruned"],
                      "sin selector: no llama al Selector y no poda")
            comprobar(len(m["desc_str"]) > len(base["desc_str"]),
                      "sin selector: el Decomposer recibe el esquema completo")
        elif sin == "decomposer":
            comprobar(llamadas == ["selector", "zeroshot", "refiner"],
                      "sin decomposer: genera con zeroshot_template")
            comprobar(m["desc_str"] == base["desc_str"], "sin decomposer: mismo esquema podado")
        else:
            comprobar(llamadas == ["selector", "decomposer"] and m["pred"] == sql_generado,
                      "sin refiner: no llama al Refiner y queda el SQL del Decomposer")


# ---------------- DIN-SQL ----------------

def verificar_dinsql(carpeta):
    import probar_dinsql as pd_

    def etapa(p):
        for inicio, nombre in [
                ("#### For the given question, use the provided tables", "autocorreccion"),
                ("# For the given question, classify", "clasificacion"),
                ("# Use the intermediate representation and the schema links", "gen_nested"),
                ("# Use the the schema links and Intermediate_representation", "gen_non_nested"),
                ("# Use the the schema links to generate", "gen_easy")]:
            if p.startswith(inicio):
                return nombre
        return "enlace"

    respuestas = {
        "enlace": "Schema_links: [cliente.nombre]",
        "clasificacion": 'Label: "NESTED" questions = ["¿cuáles?"]',
        "gen_nested": "SQL: SELECT nombre FROM cliente WHERE id IN (SELECT cliente_id FROM pedido)",
        "gen_non_nested": "SQL: SELECT nombre FROM cliente JOIN pedido ON pedido.cliente_id = cliente.id",
        "gen_easy": "SELECT nombre FROM cliente",
        "autocorreccion": " nombre FROM cliente ORDER BY nombre",
    }

    class Cliente:
        def __init__(self):
            self.llamadas = []
            self.chat = self.completions = self

        def create(self, model, messages, temperature):
            p = messages[0]["content"]
            e = etapa(p)
            enlace = (p.rsplit("chema_links: ", 1)[-1].split("\n")[0]
                      if e not in ("enlace", "autocorreccion") else "")
            self.llamadas.append((e, enlace))
            mensaje = types.SimpleNamespace(content=respuestas[e])
            return types.SimpleNamespace(choices=[types.SimpleNamespace(
                message=mensaje, finish_reason="stop")], usage=None)

    originales = comun.cliente_gemini, comun.probar, pd_.tables_json_unido, comun.RAIZ
    pd_.tables_json_unido = lambda: os.path.join(carpeta, "tables_din.json")
    comun.RAIZ = carpeta  # los registros de DIN-SQL van a la carpeta temporal

    def correr(sin):
        cliente, capturado = Cliente(), {}
        comun.cliente_gemini = lambda: (cliente, "falso", None)
        comun.probar = lambda nombre, generar, *a, **k: capturado.update(nombre=nombre, generar=generar)
        sys.argv = ["verificar"] + (["--sin", sin] if sin else [])
        pd_.main()
        fila = {"id": "prueba", "db_id": "tienda", "pregunta": "Clientes con pedidos",
                "evidencia": "", "benchmark": "spider"}
        return capturado["nombre"], cliente.llamadas, capturado["generar"](fila, None)

    print("DIN-SQL")
    try:
        nombre, base, sql = correr(None)
        etapas = [e for e, _ in base]
        print(f"  completa: {etapas} -> {sql}")
        comprobar(etapas == ["enlace", "clasificacion", "gen_nested", "autocorreccion"],
                  "llama a las 4 etapas")
        for sin in pd_.ABLACIONES:
            nombre, llamadas, sql = correr(sin)
            etapas = [e for e, _ in llamadas]
            print(f"  {nombre}: {llamadas} -> {sql}")
            if sin == "enlace":
                comprobar(etapas == ["clasificacion", "gen_nested", "autocorreccion"]
                          and llamadas[1][1] == "[]",
                          "sin enlace: no llama al enlace y la generación recibe Schema_links: []")
            elif sin == "clasificacion":
                comprobar(etapas == ["enlace", "gen_non_nested", "autocorreccion"],
                          "sin clasificación: no clasifica y usa el prompt NON-NESTED")
            else:
                comprobar(etapas == ["enlace", "clasificacion", "gen_nested"]
                          and "ORDER BY" not in sql and sql.startswith("SELECT nombre FROM cliente WHERE"),
                          "sin autocorrección: no corrige y queda el SQL generado")
    finally:
        comun.cliente_gemini, comun.probar, pd_.tables_json_unido, comun.RAIZ = originales


# ---------------- WrenAI ----------------

def verificar_wrenai(carpeta, ruta_sqlite):
    print("WrenAI")
    try:
        import wren_langchain  # noqa: F401
    except ImportError:
        print("    (se salta: wren-langchain no está instalado)")
        return
    import probar_wrenai as w
    w.CARPETA_WREN = os.path.join(carpeta, "wren")
    w.reemplazar_ormsgpack_si_esta_bloqueado()
    w.reemplazar_opendal_si_esta_bloqueado()
    benchmark = os.path.join(carpeta, "bases", "spider", "tienda")
    os.makedirs(benchmark, exist_ok=True)
    ruta = os.path.join(benchmark, "tienda.sqlite")
    with open(ruta_sqlite, "rb") as a, open(ruta, "wb") as b:
        b.write(a.read())
    sql = ("SELECT c.nombre, COUNT(*) FROM pedido p JOIN cliente c ON p.cliente_id = c.id "
           "GROUP BY c.nombre ORDER BY c.nombre")
    resultados = {}
    with contextlib.redirect_stdout(io.StringIO()):
        for relaciones in (True, False):
            tk = w.preparar_toolkit(ruta, relaciones_mdl=relaciones)
            mdl = json.load(open(tk._project_path / "target" / "mdl.json"))
            tabla = tk.query(sql)
            resultados[relaciones] = (tk._project_path, len(mdl["relationships"]),
                                      [m["name"] for m in mdl["models"]],
                                      list(zip(*[c.to_pylist() for c in tabla.columns])))
    con, sin = resultados[True], resultados[False]
    print(f"  completa: {con[1]} relaciones; sin relaciones: {sin[1]} relaciones, en {sin[0]}")
    comprobar(con[1] > 0 and sin[1] == 0, "sin relaciones: el MDL no tiene relaciones")
    comprobar(con[2] == sin[2], "sin relaciones: mismas tablas en el MDL")
    comprobar(con[0] != sin[0], "sin relaciones: el proyecto va en otra carpeta")
    comprobar(con[3] == sin[3], "sin relaciones: un JOIN explícito da el mismo resultado")
    tk = w.preparar_toolkit(ruta)
    todas = tk.get_tools(include_memory_write=False)
    sin_dry = [h for h in todas if h.name != "wren_dry_plan"]
    print(f"  completa: {[h.name for h in todas]}; sin dry_plan: {[h.name for h in sin_dry]}")
    comprobar("dry_plan" in tk.system_prompt(tools=todas)
              and "dry_plan" not in tk.system_prompt(tools=sin_dry),
              "sin dry_plan: el system prompt ya no menciona dry_plan")


def main():
    with tempfile.TemporaryDirectory() as carpeta:
        ruta = crear_base(carpeta)
        verificar_macsql(carpeta)
        verificar_dinsql(carpeta)
        verificar_wrenai(carpeta, ruta)
    print(f"\n{'Todo bien' if not FALLOS else f'{len(FALLOS)} comprobaciones fallaron'}.")
    sys.exit(1 if FALLOS else 0)


if __name__ == "__main__":
    main()
