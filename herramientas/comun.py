"""
Piezas comunes para probar las herramientas Text2SQL con las mismas reglas:

- Mismo LLM para todas, por su dirección compatible con OpenAI: Gemini (GEMINI_MODEL) o
  Groq (GROQ_MODEL), según LLM_PROVEEDOR en el archivo .env.
- Misma entrada: la pregunta y, en BIRD, también la evidencia (como en el benchmark).
- Misma forma de calificar: exactitud por ejecución, como BIRD. Se ejecutan el SQL
  generado y el correcto, y se comparan los conjuntos de filas (sin importar el orden).
- Mismo registro: SQL generado, acierto, tokens, llamadas al LLM y tiempo de cada consulta,
  en resultados/herramientas/<herramienta>.csv.
"""
import csv
import io
import os
import re
import sqlite3
import sys
import threading
import time

import pandas as pd
from dotenv import load_dotenv

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 80 consultas: 10 por grupo (src/ampliar_muestra.py); incluye las 24 de muestra_representantes.csv
MUESTRA = os.path.join(RAIZ, "resultados", "muestra", "muestra_ampliada.csv")
BASES = os.path.join(RAIZ, "data", "bases")
SALIDA = os.path.join(RAIZ, "resultados", "herramientas")
URL_GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Tiempo máximo para ejecutar un SQL. Algunas consultas de BIRD (por ejemplo, en card_games)
# tardan más de un minuto en una laptop; con un límite corto el SQL correcto no terminaba.
LIMITE_SEGUNDOS_SQL = int(os.getenv("LIMITE_SEGUNDOS_SQL", "600"))
# Las filas del SQL correcto se guardan aquí para no recalcularlas con cada herramienta
CACHE_CORRECTO = os.path.join(RAIZ, "data", "cache_sql_correcto")


PROVEEDORES = {  # direcciones compatibles con OpenAI
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ"),
}


def configuracion():
    """Devuelve (clave, modelo, url) del proveedor elegido en .env con LLM_PROVEEDOR.

    Por defecto, Gemini (GEMINI_API_KEY, GEMINI_MODEL). Con LLM_PROVEEDOR=groq se usan
    GROQ_API_KEY y GROQ_MODEL."""
    load_dotenv(os.path.join(RAIZ, ".env"))
    proveedor = os.getenv("LLM_PROVEEDOR", "gemini").lower()
    if proveedor not in PROVEEDORES:
        sys.exit(f"LLM_PROVEEDOR debe ser uno de: {', '.join(PROVEEDORES)}")
    url, prefijo = PROVEEDORES[proveedor]
    clave, modelo = os.getenv(f"{prefijo}_API_KEY"), os.getenv(f"{prefijo}_MODEL")
    if not clave or not modelo:
        sys.exit(f"Faltan {prefijo}_API_KEY o {prefijo}_MODEL en el archivo .env.")
    return clave, modelo, url


ESPERAS = [60, 120]  # segundos entre reintentos si el LLM está saturado (cada reintento gasta cuota)


ESPERADO = {"segundos": 0.0}  # tiempo de espera por reintentos (no cuenta como tiempo de la herramienta)


class ServicioNoDisponible(Exception):
    """El LLM no respondió tras varios intentos: no es un fallo de la herramienta."""


CUOTA = {"agotada": False}  # si se agota la cuota diaria, no tiene caso seguir llamando


def detalle_error(e):
    cuerpo = getattr(e, "body", None)
    if isinstance(cuerpo, list) and cuerpo:
        cuerpo = cuerpo[0]
    if isinstance(cuerpo, dict):
        cuerpo = cuerpo.get("error", cuerpo)
        if isinstance(cuerpo, dict):
            return str(cuerpo.get("message", cuerpo))
    return str(cuerpo or e)


def llamar_con_reintentos(funcion, *args, **kwargs):
    from openai import APIConnectionError, APIStatusError, APITimeoutError
    if CUOTA["agotada"]:
        raise ServicioNoDisponible("cuota diaria del LLM agotada")
    for i, espera in enumerate(ESPERAS + [None]):
        try:
            return funcion(*args, **kwargs)
        except (APIStatusError, APIConnectionError, APITimeoutError) as e:
            codigo = getattr(e, "status_code", None)
            if codigo is not None and codigo not in (429, 500, 502, 503, 504):
                raise  # error de la petición, no de saturación
            detalle = detalle_error(e)
            if codigo == 429 and re.search(r"per ?day|PerDay|daily|\(TPD\)|\(RPD\)", detalle, re.I):
                CUOTA["agotada"] = True
                print(f"    Se agotó la cuota DIARIA gratuita del LLM: {detalle[:200]}",
                      file=sys.stderr)
                raise ServicioNoDisponible("cuota diaria del LLM agotada")
            if espera is None:
                raise ServicioNoDisponible(f"El LLM no respondió tras {len(ESPERAS) + 1} "
                                           f"intentos (último error {codigo}: {detalle[:150]})")
            # A stderr, para que se vea aunque la herramienta oculte sus mensajes
            print(f"    LLM no disponible ({codigo or type(e).__name__}: {detalle[:120]}); "
                  f"reintento en {espera} s...", file=sys.stderr)
            time.sleep(espera)
            ESPERADO["segundos"] += espera


class ContadorUso:
    """Cuenta llamadas y tokens de un cliente OpenAI sin cambiar la herramienta."""

    def __init__(self, cliente):
        self.llamadas = self.entrada = self.salida = 0
        original = cliente.chat.completions.create

        rpm = float(os.getenv("LLM_RPM", os.getenv("GEMINI_RPM", "5")))  # solicitudes por minuto
        intervalo = 60.0 / rpm + 1 if rpm > 0 else 0
        ultima = {"t": 0.0}

        def create(*args, **kwargs):
            # Espaciar las llamadas para no pasar el límite por minuto del nivel gratuito
            falta = ultima["t"] + intervalo - time.time()
            if falta > 0:
                time.sleep(falta)
                ESPERADO["segundos"] += falta
            ultima["t"] = time.time()
            # Gemini rechaza parámetros enviados como null (por ejemplo, stop=None que
            # manda Vanna); se quitan sin cambiar nada más de la petición.
            kwargs = {k: v for k, v in kwargs.items() if v is not None}
            r = llamar_con_reintentos(original, *args, **kwargs)
            self.llamadas += 1
            if getattr(r, "usage", None):
                self.entrada += r.usage.prompt_tokens or 0
                self.salida += r.usage.completion_tokens or 0
            return r

        cliente.chat.completions.create = create

    def reiniciar(self):
        self.llamadas = self.entrada = self.salida = 0


def cliente_gemini(timeout=180):
    """Cliente del LLM elegido (Gemini o Groq), con contador de uso y límite por minuto."""
    from openai import OpenAI
    clave, modelo, url = configuracion()
    cliente = OpenAI(api_key=clave, base_url=url, timeout=timeout, max_retries=0)
    return cliente, modelo, ContadorUso(cliente)


def cargar_muestra(grupos=None):
    m = pd.read_csv(MUESTRA).fillna("")
    if grupos:
        m = m[m.grupo.isin(grupos)]
    return m


def ruta_base(fila):
    ruta = os.path.join(BASES, fila["benchmark"], fila["db_id"], f"{fila['db_id']}.sqlite")
    if not os.path.exists(ruta):
        sys.exit(f"Falta la base {ruta}. Corre antes: python herramientas/descargar_bases.py")
    return ruta


def pregunta_completa(fila):
    """Pregunta tal como la recibe cada herramienta (en BIRD, con su evidencia)."""
    if fila["evidencia"]:
        return f"{fila['pregunta']} (Evidence: {fila['evidencia']})"
    return fila["pregunta"]


def esquema_ddl(ruta):
    con = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
    ddl = [r[0] for r in con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL")]
    con.close()
    return ddl


def limpiar_sql(texto):
    """Quita bloques ```sql``` y texto de más alrededor de la consulta."""
    if not texto:
        return ""
    m = re.search(r"```(?:sql)?\s*(.*?)```", texto, re.S | re.I)
    if m:
        texto = m.group(1)
    else:  # bloque sin cerrar (por ejemplo, cortado en ";")
        texto = re.sub(r"^\s*```(?:sql)?\s*", "", texto, flags=re.I)
    return texto.strip().rstrip(";").strip()


def ejecutar(ruta, sql):
    con = sqlite3.connect(f"file:{ruta}?mode=ro", uri=True)
    limite = time.time() + LIMITE_SEGUNDOS_SQL
    con.set_progress_handler(lambda: int(time.time() > limite), 10000)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def filas_correctas(ruta, sql):
    """Filas del SQL correcto, guardadas en data/cache_sql_correcto/ la primera vez."""
    import hashlib
    import pickle
    clave = hashlib.sha1(f"{os.path.basename(ruta)}\n{sql}".encode("utf-8")).hexdigest()
    archivo = os.path.join(CACHE_CORRECTO, f"{clave}.pkl")
    if os.path.exists(archivo):
        with open(archivo, "rb") as f:
            return pickle.load(f)
    filas = ejecutar(ruta, sql)
    os.makedirs(CACHE_CORRECTO, exist_ok=True)
    with open(archivo, "wb") as f:
        pickle.dump(filas, f)
    return filas


def normalizar(filas):
    """Filas comparables entre motores distintos (por ejemplo, SQLite y DuckDB): números
    como float redondeado, fechas y otros valores como texto."""
    import decimal
    salida = set()
    for fila in filas:
        valores = []
        for v in fila:
            if isinstance(v, bool):
                v = int(v)
            if isinstance(v, (int, float, decimal.Decimal)):
                v = round(float(v), 4)
            elif v is not None and not isinstance(v, str):
                v = str(v)
            valores.append(v)
        salida.add(tuple(valores))
    return salida


def calificar(ruta, sql_generado, sql_correcto, ejecutor=None):
    """Devuelve (acierto, error). Acierto = mismas filas que el SQL correcto.

    `ejecutor(ruta, sql) -> filas` (opcional) ejecuta el SQL generado en otro motor (WrenAI
    ejecuta en DuckDB); en ese caso los valores de ambos lados se normalizan."""
    try:
        esperado = set(filas_correctas(ruta, sql_correcto))
    except Exception as e:
        return False, f"el SQL correcto no se ejecuta: {e}"
    if not sql_generado:
        return False, "no generó SQL"
    try:
        obtenido = (ejecutor or ejecutar)(ruta, sql_generado)
    except Exception as e:
        return False, f"error al ejecutar: {str(e)[:300]}"
    if ejecutor:
        # DuckDB puede devolver listas dentro de una celda; normalizar las pasa a texto
        return normalizar(obtenido) == normalizar(esperado), ""
    return set(obtenido) == esperado, ""


# Precio de gpt-oss-120b en Groq, en USD por millón de tokens, desde el 1 de diciembre de 2026
# (antes: 0.15 y 0.60). Coincide con el costo que muestra la consola de Groq. Se pueden
# cambiar en .env.
PRECIO_ENTRADA = float(os.getenv("PRECIO_ENTRADA", "0.33"))
PRECIO_SALIDA = float(os.getenv("PRECIO_SALIDA", "0.71"))


def leer_resultados(ruta):
    """Lee un CSV de resultados aunque un editor lo haya guardado con columnas alineadas.

    Extensiones como Rainbow CSV (botón Align) rellenan cada celda con espacios. Aquí se
    quitan antes de que pandas lea el archivo, así que los tipos quedan como siempre."""
    if not os.path.exists(ruta):
        return pd.DataFrame()
    with open(ruta, newline="", encoding="utf-8") as archivo:
        filas = [[celda.strip() for celda in fila] for fila in csv.reader(archivo)]
    texto = io.StringIO()
    csv.writer(texto).writerows(filas)
    texto.seek(0)
    return pd.read_csv(texto)


def costo(entrada, salida):
    """Costo estimado en USD si se pagara el uso (en el plan gratuito no se paga)."""
    return (entrada * PRECIO_ENTRADA + salida * PRECIO_SALIDA) / 1e6


def normalizar_sql(sql):
    """Forma canónica de un SQL para comparar repeticiones: ignora espacios, mayúsculas y el
    orden de las condiciones unidas con AND en WHERE/HAVING. El orden de las columnas del
    SELECT sí cuenta (puede romper el código que use el resultado)."""
    texto = " ".join(str(sql or "").split())
    try:
        import sqlglot
        from sqlglot import exp
        arbol = sqlglot.parse_one(texto, read="sqlite")
        for clausula in list(arbol.find_all(exp.Where, exp.Having)):
            condicion = clausula.this
            if isinstance(condicion, exp.And):
                partes = sorted(condicion.flatten(), key=lambda c: c.sql(dialect="sqlite"))
                clausula.set("this", exp.and_(*partes))
        return arbol.sql(dialect="sqlite", normalize=True, pretty=False).lower()
    except Exception:
        return texto.lower()


def agregar_opciones(parser):
    """Opciones comunes de los scripts de prueba."""
    parser.add_argument("--grupos", nargs="*", help="Por ejemplo: G1 G2 (por defecto, todos)")
    parser.add_argument("--max", type=int, default=None,
                        help="Cuántas consultas nuevas correr como máximo (por ejemplo, 20 al día)")
    parser.add_argument("--repetir", action="store_true",
                        help="Volver a correr también las consultas que ya tienen resultado")
    parser.add_argument("--ids", nargs="*", help="Solo estas consultas (por ejemplo: bird-518)")
    parser.add_argument("--ronda", type=int, default=1,
                        help="Número de ronda (1, 2, 3...): cada ronda corre cada consulta una vez; "
                             "en el CSV queda la mediana de las rondas hechas")


def probar(herramienta, generar, grupos=None, preparar=None, ejecutor=None, maximo=None,
           repetir=False, ids=None, ronda=1):
    """Corre `generar(fila, ruta) -> sql` en cada consulta y guarda los resultados.

    Las mediciones se repiten por rondas: la ronda 1 corre cada consulta una vez; cuando
    todas las configuraciones tienen la ronda 1, se corre la ronda 2, y así. Cada corrida
    queda en <herramienta>_ejecuciones.csv (columna ronda) y en <herramienta>.csv queda, por
    consulta, la mediana de tiempo, tokens y llamadas de las rondas hechas, el rango
    intercuartil del tiempo, cuántas rondas acertaron y cuántas versiones de SQL generó.

    Sigue donde se quedó: salta las consultas que ya tienen esa ronda (las PENDIENTES sí se
    vuelven a correr), salvo con `repetir`. `maximo` limita cuántas se corren esta vez.
    `preparar(ruta)` (opcional) se llama una vez por base de datos, antes de sus consultas.
    `ejecutor(ruta, sql)` (opcional): ver calificar."""
    muestra = cargar_muestra(grupos)
    if ids:
        muestra = muestra[muestra.id.isin(ids)]
        repetir = True  # si se piden por id, se corren aunque ya tengan resultado
    completa = cargar_muestra()
    _, modelo, _ = configuracion()
    os.makedirs(SALIDA, exist_ok=True)
    nombre = herramienta.lower().replace(" ", "_")
    ruta_csv = os.path.join(SALIDA, f"{nombre}.csv")
    ruta_ejec = os.path.join(SALIDA, f"{nombre}_ejecuciones.csv")
    viejo = leer_resultados(ruta_csv)
    ejec = leer_resultados(ruta_ejec)
    if len(ejec) and "ronda" not in ejec and "repeticion" in ejec:
        ejec = ejec.rename(columns={"repeticion": "ronda"})
    # Resultados anteriores a las rondas: cuentan como ronda 1
    if len(viejo):
        con_ejec = set(ejec.id.astype(str)) if len(ejec) else set()
        previas = viejo[~viejo.sin_respuesta_llm.astype(bool) & ~viejo.id.astype(str).isin(con_ejec)]
        if len(previas):
            semilla = pd.DataFrame({
                "id": previas.id, "ronda": 1, "sql_generado": previas.sql_generado.fillna(""),
                "sql_normalizado": previas.sql_generado.fillna("").map(normalizar_sql),
                "acierto": previas.acierto, "error": previas.error.fillna(""),
                "sin_respuesta_llm": False, "llamadas_llm": previas.llamadas_llm,
                "tokens_entrada": previas.tokens_entrada, "tokens_salida": previas.tokens_salida,
                "segundos": previas.segundos, "fecha": ""})
            ejec = pd.concat([ejec, semilla], ignore_index=True)
            ejec.to_csv(ruta_ejec, index=False)
    hechas = set()
    if len(ejec) and not repetir:
        hechas = set(ejec[ejec.ronda == ronda].id.astype(str))
    porhacer = muestra[~muestra.id.astype(str).isin(hechas)]
    if maximo is not None:
        porhacer = porhacer.head(maximo)
    saltadas = int(muestra.id.astype(str).isin(hechas).sum())
    print(f"Ronda {ronda}." + (f" Se saltan {saltadas} consultas que ya la tienen." if saltadas else "")
          + f" Se corren {len(porhacer)}.\n")

    def guardar(filas):
        nuevo = pd.DataFrame(filas)
        base = viejo
        if len(base) and len(nuevo):
            base = base[~base.id.astype(str).isin(nuevo.id.astype(str))]
        todo = pd.concat([base, nuevo], ignore_index=True)
        # grupo y nivel según la muestra actual (por si cambió la asignación de grupos)
        info = completa.set_index("id")
        todo["grupo"] = todo.id.map(info["grupo"]).fillna(todo["grupo"])
        todo.sort_values(["grupo", "benchmark", "id"]).to_csv(ruta_csv, index=False)
        return todo

    def agregar(f, corridas):
        q1, q3 = corridas.segundos.quantile([0.25, 0.75])
        ultima = corridas.sort_values("ronda").iloc[0]
        return {"herramienta": herramienta, "modelo": modelo, "grupo": f["grupo"],
                "benchmark": f["benchmark"], "id": f["id"], "db_id": f["db_id"],
                "nivel": f["nivel"], "pregunta": f["pregunta"], "sql_correcto": f["sql"],
                "sql_generado": ultima.sql_generado,
                # acierto por mayoría de las rondas (con 1 ronda, el de esa ronda)
                "acierto": bool(corridas.acierto.astype(bool).sum() * 2 > len(corridas)),
                "error": ultima.error, "sin_respuesta_llm": False,
                "llamadas_llm": corridas.llamadas_llm.median(),
                "tokens_entrada": corridas.tokens_entrada.median(),
                "tokens_salida": corridas.tokens_salida.median(),
                "segundos": round(corridas.segundos.median(), 1),
                "rondas": len(corridas),
                "aciertos_rondas": f"{int(corridas.acierto.astype(bool).sum())}/{len(corridas)}",
                "segundos_iqr": round(q3 - q1, 1),
                "versiones_sql": corridas.sql_normalizado.fillna("").nunique(),
                "versiones_sql_texto": corridas.sql_generado.fillna("").map(
                    lambda x: " ".join(str(x).split())).nunique()}

    filas, preparadas = [], set()
    gasto = {"entrada": 0, "salida": 0, "aciertos": 0, "corridas": 0}
    todo = guardar(filas) if len(viejo) else pd.DataFrame()
    for _, f in porhacer.iterrows():
        if CUOTA["agotada"]:
            print("\nSe agotó la cuota diaria del LLM: se detiene aquí. Vuelve a correr el mismo "
                  "comando mañana y seguirá donde se quedó.")
            break
        ruta = ruta_base(f)
        if preparar and ruta not in preparadas:
            preparar(ruta)
            preparadas.add(ruta)
        uso = generar.uso
        uso.reiniciar()
        ESPERADO["segundos"] = 0.0
        inicio, error, sin_servicio = time.time(), "", False
        try:
            sql = limpiar_sql(generar(f, ruta))
        except ServicioNoDisponible as e:
            sql, error, sin_servicio = "", f"sin respuesta del LLM: {e}", True
        except Exception as e:
            detalle = getattr(e, "body", None) or str(e)
            sql, error = "", f"la herramienta falló: {type(e).__name__}: {str(detalle)[:300]}"
        segundos = round(time.time() - inicio - ESPERADO["segundos"], 1)
        acierto, error_cal = calificar(ruta, sql, f["sql"], ejecutor) if not error else (False, error)
        gasto["entrada"] += uso.entrada
        gasto["salida"] += uso.salida
        marca = "ACIERTO" if acierto else ("PENDIENTE" if sin_servicio else "FALLO")
        print(f"{f['grupo']} {f['benchmark']:6} {f['id']:12} {marca:9} {segundos:6.1f} s "
              f"{uso.entrada:6} entrada + {uso.salida:5} salida  {(error or error_cal)[:120]}")
        if sin_servicio:
            if not (len(ejec) and (ejec.id.astype(str) == str(f["id"])).any()):
                filas.append({"herramienta": herramienta, "modelo": modelo, "grupo": f["grupo"],
                              "benchmark": f["benchmark"], "id": f["id"], "db_id": f["db_id"],
                              "nivel": f["nivel"], "pregunta": f["pregunta"],
                              "sql_correcto": f["sql"], "sql_generado": "", "acierto": False,
                              "error": error, "sin_respuesta_llm": True, "llamadas_llm": uso.llamadas,
                              "tokens_entrada": uso.entrada, "tokens_salida": uso.salida,
                              "segundos": segundos, "rondas": 0})
                todo = guardar(filas)
            continue
        gasto["aciertos"] += int(acierto)
        gasto["corridas"] += 1
        corrida = {"id": f["id"], "ronda": ronda, "sql_generado": sql,
                   "sql_normalizado": normalizar_sql(sql), "acierto": acierto,
                   "error": error or error_cal, "sin_respuesta_llm": False,
                   "llamadas_llm": uso.llamadas, "tokens_entrada": uso.entrada,
                   "tokens_salida": uso.salida, "segundos": segundos,
                   "fecha": time.strftime("%Y-%m-%d %H:%M:%S")}
        if len(ejec):
            ejec = ejec[~((ejec.id.astype(str) == str(f["id"])) & (ejec.ronda == ronda))]
        ejec = pd.concat([ejec, pd.DataFrame([corrida])], ignore_index=True)
        ejec.sort_values(["id", "ronda"]).to_csv(ruta_ejec, index=False)
        corridas = ejec[ejec.id.astype(str) == str(f["id"])]
        filas.append(agregar(f, corridas))
        todo = guardar(filas)
        if len(corridas) > 1:
            ult = filas[-1]
            print(f"   {len(corridas)} rondas: mediana {ult['segundos']} s (IQR {ult['segundos_iqr']} s),"
                  f" aciertos {ult['aciertos_rondas']}, versiones de SQL: {ult['versiones_sql']}")
    if gasto["corridas"] or gasto["entrada"]:
        print(f"\nEsta vez: {gasto['aciertos']} de {gasto['corridas']} aciertos. Tokens: "
              f"{gasto['entrada']} de entrada y {gasto['salida']} de salida "
              f"(costo estimado: {costo(gasto['entrada'], gasto['salida']):.4f} USD).")
    if not len(todo):
        todo = guardar(filas)
    if len(todo):
        todo = todo[todo.id.astype(str).isin(completa.id.astype(str))]  # solo las de la muestra
    resueltas = todo[~todo.sin_respuesta_llm.astype(bool)] if len(todo) else todo
    print(f"{herramienta} en total: {len(resueltas)} de {len(completa)} consultas con resultado, "
          f"{int(resueltas.acierto.sum()) if len(resueltas) else 0} aciertos. "
          f"Resultados en {os.path.relpath(ruta_csv, RAIZ)}")
    pendientes = len(completa) - len(resueltas)
    if pendientes:
        print(f"Faltan {pendientes} consultas: vuelve a correr el mismo comando (con --max si "
              f"quieres limitar cuántas) y seguirá donde se quedó.")
