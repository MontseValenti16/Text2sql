"""Vuelve a calificar los SQL ya guardados con tres criterios, sin llamar al LLM.

Lee resultados/herramientas/<herramienta>_ejecuciones.csv (una fila por consulta y ronda),
vuelve a ejecutar el SQL generado y el correcto, y le pone a cada corrida un código:

  acierto          mismas filas y mismas columnas en el mismo orden (modo BIRD: es lo que
                   califica probar_*.py)
  orden_columnas   mismas filas si se reordenan las columnas (Spider, en su evaluación por
                   ejecución, lo cuenta como acierto)
  columnas_de_mas  trae todas las columnas correctas, en cualquier orden, más otras que no
                   se piden (se cuenta como error, pero se reporta aparte)
  fallo            el resultado no coincide de ninguna de esas formas
  error            no generó SQL o el SQL no se pudo ejecutar

Con eso se reportan tres porcentajes:
  modo BIRD                    = acierto
  modo Spider                  = acierto + orden_columnas
  incluyendo columnas de más   = acierto + orden_columnas + columnas_de_mas

Guarda:
  resultados/herramientas/recalificacion.csv          una fila por consulta, herramienta y ronda
  resultados/herramientas/recalificacion_resumen.csv  aciertos por herramienta, ronda y modo

Uso:
  python herramientas/recalificar.py                       # todas las herramientas
  python herramientas/recalificar.py --herramientas vanna mac-sql
"""
import argparse
import itertools
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

CARPETA = os.path.join(comun.RAIZ, "resultados", "herramientas")
HERRAMIENTAS = ["vanna", "mac-sql", "wrenai", "din-sql", "opencode", "opencode_t0"]
# Ablaciones (si no existen sus resultados, se saltan)
ABLACIONES = ["mac-sql_sin_selector", "mac-sql_sin_decomposer", "mac-sql_sin_refiner",
              "din-sql_sin_enlace", "din-sql_sin_clasificacion", "din-sql_sin_autocorreccion",
              "wrenai_sin_dry_plan", "wrenai_sin_relaciones"]
CODIGOS = ["acierto", "orden_columnas", "columnas_de_mas", "fallo", "error"]
MODOS = {  # qué códigos cuentan como acierto en cada modo
    "modo_bird": {"acierto"},
    "modo_spider": {"acierto", "orden_columnas"},
    "con_columnas_de_mas": {"acierto", "orden_columnas", "columnas_de_mas"},
}
MAX_ASIGNACIONES = 200_000  # tope de combinaciones de columnas que se prueban


def valor_comparable(v, normalizar):
    """Cada valor tal como lo compara comun.calificar: tal cual (SQLite) o normalizado
    (WrenAI, que ejecuta en DuckDB)."""
    if not normalizar:
        return v
    return next(iter(comun.normalizar([(v,)])))[0]


def comparar(esperado, obtenido, normalizar=False):
    """Código de la corrida a partir de las filas correctas y las generadas."""
    esperado = {tuple(valor_comparable(v, normalizar) for v in fila) for fila in esperado}
    obtenido = {tuple(valor_comparable(v, normalizar) for v in fila) for fila in obtenido}
    if obtenido == esperado:
        return "acierto"
    if not esperado or not obtenido:
        return "fallo"
    k = len(next(iter(esperado)))
    m = len(next(iter(obtenido)))
    if m < k:
        return "fallo"
    # Una columna generada solo puede corresponder a una correcta si tiene los mismos valores.
    valores_esp = [{fila[j] for fila in esperado} for j in range(k)]
    valores_obt = [{fila[i] for fila in obtenido} for i in range(m)]
    candidatas = [[i for i in range(m) if valores_obt[i] == valores_esp[j]] for j in range(k)]
    if any(not c for c in candidatas):
        return "fallo"
    probadas = 0
    for asignacion in itertools.product(*candidatas):
        if len(set(asignacion)) < k:
            continue
        probadas += 1
        if probadas > MAX_ASIGNACIONES:
            break
        if {tuple(fila[i] for i in asignacion) for fila in obtenido} == esperado:
            if m == k:
                return "orden_columnas"
            return "columnas_de_mas"
    return "fallo"


def ejecutor_wrenai(relaciones_mdl=True):
    """Ejecuta el SQL de WrenAI igual que en la prueba: con su toolkit, sobre la copia DuckDB
    (con el MDL sin relaciones en la ablación wrenai_sin_relaciones)."""
    import probar_wrenai as w
    w.reemplazar_ormsgpack_si_esta_bloqueado()
    w.reemplazar_opendal_si_esta_bloqueado()
    toolkits = {}

    def ejecutar(ruta, sql):
        if ruta not in toolkits:
            toolkits[ruta] = w.preparar_toolkit(ruta, relaciones_mdl)
        tabla = toolkits[ruta].query(sql)
        return list(zip(*[columna.to_pylist() for columna in tabla.columns]))

    return ejecutar


def recalificar(herramienta, muestra):
    ruta_ejec = os.path.join(CARPETA, f"{herramienta}_ejecuciones.csv")
    ejec = comun.leer_resultados(ruta_ejec)
    if ejec.empty:
        print(f"{herramienta}: no hay {os.path.basename(ruta_ejec)}; se salta.")
        return []
    if "repeticion" in ejec.columns:
        ejec = ejec.rename(columns={"repeticion": "ronda"})
    es_wren = herramienta.startswith("wrenai")
    ejecutar = (ejecutor_wrenai(herramienta != "wrenai_sin_relaciones") if es_wren
                else comun.ejecutar)
    filas = []
    total = len(ejec)
    for n, c in enumerate(ejec.itertuples(index=False), 1):
        f = muestra.loc[str(c.id)]
        ruta = comun.ruta_base(f)
        sql = "" if pd.isna(c.sql_generado) else str(c.sql_generado)
        try:
            esperado = comun.filas_correctas(ruta, f["sql"])
        except Exception as e:  # no debería pasar: el SQL correcto ya se ejecutó antes
            codigo, detalle = "error", f"el SQL correcto no se ejecuta: {e}"
        else:
            if not sql.strip():
                codigo, detalle = "error", "no generó SQL"
            else:
                try:
                    obtenido = ejecutar(ruta, sql)
                    codigo, detalle = comparar(esperado, obtenido, normalizar=es_wren), ""
                except Exception as e:
                    codigo, detalle = "error", f"error al ejecutar: {str(e)[:200]}"
        acierto_guardado = str(c.acierto).strip().lower() in ("true", "1")
        filas.append({"herramienta": herramienta, "id": c.id, "grupo": f["grupo"],
                      "benchmark": f["benchmark"], "ronda": int(c.ronda), "codigo": codigo,
                      **{modo: codigo in codigos for modo, codigos in MODOS.items()},
                      "acierto_guardado": acierto_guardado, "detalle": detalle})
        if (codigo == "acierto") != acierto_guardado:
            print(f"  Aviso: {herramienta} {c.id} ronda {c.ronda}: ahora da '{codigo}', "
                  f"pero en la prueba {'acertó' if acierto_guardado else 'falló'}.")
        print(f"\r{herramienta}: {n}/{total}", end="", flush=True)
    print()
    return filas


def resumen(df):
    """Aciertos por herramienta y ronda en cada modo, y por mayoría de rondas."""
    filas = []
    for herramienta, d in df.groupby("herramienta", sort=False):
        for ronda, r in d.groupby("ronda"):
            filas.append({"herramienta": herramienta, "ronda": str(ronda), "consultas": len(r),
                          **{modo: int(r[modo].sum()) for modo in MODOS},
                          **{f"codigo_{c}": int((r.codigo == c).sum()) for c in CODIGOS}})
        por_id = d.groupby("id")
        rondas = por_id.ronda.count()
        fila = {"herramienta": herramienta, "ronda": "mayoría", "consultas": len(rondas)}
        for modo in MODOS:  # acierto si acierta en más de la mitad de sus rondas
            fila[modo] = int((por_id[modo].sum() * 2 > rondas).sum())
        filas.append(fila)
    return pd.DataFrame(filas)


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--herramientas", nargs="+", default=HERRAMIENTAS + ABLACIONES,
                   choices=HERRAMIENTAS + ABLACIONES)
    args = p.parse_args()
    muestra = comun.cargar_muestra()
    muestra["id"] = muestra["id"].astype(str)
    muestra = muestra.set_index("id", drop=False)

    filas = []
    for herramienta in args.herramientas:
        filas += recalificar(herramienta, muestra)
    if not filas:
        sys.exit("No hay ejecuciones que recalificar.")
    df = pd.DataFrame(filas)
    df.to_csv(os.path.join(CARPETA, "recalificacion.csv"), index=False)
    res = resumen(df)
    res.to_csv(os.path.join(CARPETA, "recalificacion_resumen.csv"), index=False)

    distintas = int((df.codigo.eq("acierto") != df.acierto_guardado).sum())
    print(f"\nCorridas cuyo acierto estricto no coincide con el de la prueba: {distintas} "
          "(deberían ser 0; si no, revisar los avisos de arriba).\n")
    print("Aciertos por herramienta y ronda (de 80):")
    print(res[["herramienta", "ronda", *MODOS]].to_string(index=False))
    print("\nResultados en resultados/herramientas/recalificacion.csv y recalificacion_resumen.csv")


if __name__ == "__main__":
    main()
