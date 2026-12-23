"""Promedio, desviación estándar y pruebas estadísticas de las rondas, con gráficas.

Lee resultados/herramientas/recalificacion.csv (una fila por herramienta, consulta y ronda,
con los tres modos de recalificar.py) y los <herramienta>_ejecuciones.csv (tokens y tiempo).
No llama al LLM ni vuelve a ejecutar SQL. Funciona con cualquier número de rondas.

Qué calcula, en cada modo (modo_bird, modo_spider, con_columnas_de_mas):

  Por ronda      aciertos de cada herramienta en cada ronda (de 80), su promedio y su
                 desviación estándar muestral entre rondas.
  Por grupo      lo mismo para G1 a G8 (de 10 consultas cada uno).
  Pruebas        para cada par de herramientas:
                   - t de Welch sobre los aciertos por ronda (pocas muestras: una por ronda);
                   - t pareada y Wilcoxon pareado sobre las 80 consultas, usando la fracción
                     de rondas que acierta cada herramienta en cada consulta (por ejemplo 3/4);
                 con corrección de Holm para el número de pares.

Guarda:
  resultados/herramientas/estadisticas_rondas.csv
  resultados/herramientas/estadisticas_grupos.csv
  resultados/herramientas/estadisticas_pruebas.csv
  resultados/herramientas/estadisticas_ablaciones.csv   (si hay ablaciones recalificadas)
  resultados/herramientas/graficas/*.png

Ablaciones: cada variante (por ejemplo mac-sql_sin_refiner) se compara con su herramienta
completa: promedio y desviación de cada una, diferencia, consultas que gana o pierde y las
mismas pruebas (Welch sobre rondas; t pareada y Wilcoxon sobre consultas), con Holm por el
número de variantes.

Uso:
  python herramientas/estadisticas.py
"""

import itertools
import os
import sys

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy import stats  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comun  # noqa: E402

DIR = os.path.join("resultados", "herramientas")
DIR_GRAFICAS = os.path.join(DIR, "graficas")
HERRAMIENTAS = ["mac-sql", "din-sql", "opencode", "opencode_t0", "vanna", "wrenai"]
NOMBRES = {"mac-sql": "MAC-SQL", "din-sql": "DIN-SQL", "opencode": "opencode",
           "opencode_t0": "opencode (t=0)", "vanna": "Vanna", "wrenai": "WrenAI"}
MODOS = ["modo_bird", "modo_spider", "con_columnas_de_mas"]
GRUPOS = [f"G{i}" for i in range(1, 9)]
COLOR = "#4C72B0"
ABLACIONES = {"mac-sql": ["selector", "decomposer", "refiner"],
              "din-sql": ["enlace", "clasificacion", "autocorreccion"],
              "wrenai": ["dry_plan", "relaciones"]}
NOMBRES_FASE = {"selector": "sin Selector", "decomposer": "sin Decomposer", "refiner": "sin Refiner",
                "enlace": "sin enlace de esquema", "clasificacion": "sin clasificación",
                "autocorreccion": "sin autocorrección", "dry_plan": "sin dry plan",
                "relaciones": "sin relaciones"}


def holm(p):
    """Corrección de Holm-Bonferroni. Devuelve los p ajustados en el mismo orden."""
    p = np.asarray(p, dtype=float)
    orden = np.argsort(p)
    m = len(p)
    ajustados = np.empty(m)
    acumulado = 0.0
    for rango, i in enumerate(orden):
        acumulado = max(acumulado, min(1.0, (m - rango) * p[i]))
        ajustados[i] = acumulado
    return ajustados


def por_ronda(df):
    filas = []
    for herramienta, modo in itertools.product(HERRAMIENTAS, MODOS):
        d = df[df.herramienta == herramienta]
        aciertos = d.groupby("ronda")[modo].sum().sort_index()
        fila = {"herramienta": herramienta, "modo": modo, "rondas": len(aciertos),
                "promedio": aciertos.mean(), "desviacion": aciertos.std(ddof=1),
                "minimo": aciertos.min(), "maximo": aciertos.max()}
        fila.update({f"ronda_{r}": int(v) for r, v in aciertos.items()})
        filas.append(fila)
    return pd.DataFrame(filas)


def por_grupo(df):
    filas = []
    for herramienta in HERRAMIENTAS:
        d = df[df.herramienta == herramienta]
        for modo in MODOS:
            aciertos = d.groupby(["grupo", "ronda"])[modo].sum().unstack("ronda")
            for grupo in GRUPOS:
                fila = aciertos.loc[grupo]
                filas.append({"herramienta": herramienta, "modo": modo, "grupo": grupo,
                              "consultas": int(d[d.ronda == d.ronda.min()].grupo.eq(grupo).sum()),
                              "promedio": fila.mean(), "desviacion": fila.std(ddof=1)})
    return pd.DataFrame(filas)


def pruebas(df):
    filas = []
    for modo in MODOS:
        # fracción de rondas acertadas por consulta (filas: id, columnas: herramienta)
        fraccion = df.groupby(["id", "herramienta"])[modo].mean().unstack("herramienta")
        totales = df.groupby(["herramienta", "ronda"])[modo].sum()
        bloque = []
        for a, b in itertools.combinations(HERRAMIENTAS, 2):
            pares = fraccion[[a, b]].dropna()  # empareja por id de consulta
            ra, rb = totales[a].values, totales[b].values
            p_welch = stats.ttest_ind(ra, rb, equal_var=False).pvalue
            if np.allclose(pares[a], pares[b]):
                p_par = p_wil = 1.0
            else:
                p_par = stats.ttest_rel(pares[a], pares[b]).pvalue
                p_wil = stats.wilcoxon(pares[a], pares[b], zero_method="zsplit").pvalue
            bloque.append({"herramienta_a": a, "herramienta_b": b, "modo": modo,
                           "consultas": len(pares),
                           "diferencia_promedio": ra.mean() - rb.mean(),
                           "consultas_mejor_a": int((pares[a] > pares[b]).sum()),
                           "consultas_mejor_b": int((pares[b] > pares[a]).sum()),
                           "p_welch": p_welch, "p_pareado": p_par, "p_wilcoxon": p_wil})
        bloque = pd.DataFrame(bloque)
        for col in ["p_welch", "p_pareado", "p_wilcoxon"]:
            bloque[f"{col}_holm"] = holm(bloque[col].fillna(1.0))
        filas.append(bloque)
    return pd.concat(filas, ignore_index=True)


def ablaciones(df, modo="modo_bird"):
    """Cada variante sin una fase frente a su herramienta completa."""
    presentes = set(df.herramienta)
    filas = []
    for base, fases in ABLACIONES.items():
        for fase in fases:
            var = f"{base}_sin_{fase}"
            if var not in presentes or base not in presentes:
                continue
            tb = df[df.herramienta == base].groupby("ronda")[modo].sum()
            tv = df[df.herramienta == var].groupby("ronda")[modo].sum()
            fr = (df[df.herramienta.isin([base, var])]
                  .groupby(["id", "herramienta"])[modo].mean().unstack("herramienta").dropna())
            if np.allclose(fr[base], fr[var]):
                p_par = p_wil = 1.0
            else:
                p_par = stats.ttest_rel(fr[var], fr[base]).pvalue
                p_wil = stats.wilcoxon(fr[var], fr[base], zero_method="zsplit").pvalue
            p_welch = stats.ttest_ind(tv.values, tb.values, equal_var=False).pvalue \
                if len(tv) > 1 and len(tb) > 1 else np.nan
            filas.append({"herramienta": base, "fase_quitada": fase, "variante": var,
                          "modo": modo, "rondas_variante": len(tv),
                          "promedio_completa": tb.mean(), "desviacion_completa": tb.std(ddof=1),
                          "promedio_sin_fase": tv.mean(), "desviacion_sin_fase": tv.std(ddof=1),
                          "diferencia": tv.mean() - tb.mean(),
                          "consultas_que_pierde": int((fr[var] < fr[base]).sum()),
                          "consultas_que_gana": int((fr[var] > fr[base]).sum()),
                          "p_welch": p_welch, "p_pareado": p_par, "p_wilcoxon": p_wil})
    r = pd.DataFrame(filas)
    if len(r):
        for prefijo, col in (("completa", "herramienta"), ("sin_fase", "variante")):
            c = r[col].map(costo_variante)
            for k in ("costo_medio", "llamadas", "segundos_mediana"):
                r[f"{k}_{prefijo}"] = c.map(lambda d: d[k] if d else np.nan)
        for col in ["p_welch", "p_pareado", "p_wilcoxon"]:
            r[f"{col}_holm"] = holm(r[col].fillna(1.0))
    return r


def grafica_ablaciones(ab):
    fig, ax = plt.subplots(figsize=(9, 4))
    etiquetas, x = [], 0
    colores = {"mac-sql": "#4C72B0", "din-sql": "#DD8452", "wrenai": "#8C564B"}
    for base in ABLACIONES:
        d = ab[ab.herramienta == base]
        if d.empty:
            continue
        f0 = d.iloc[0]
        ax.bar(x, f0.promedio_completa, yerr=f0.desviacion_completa, capsize=4,
               color=colores[base], width=0.7)
        etiquetas.append(f"{NOMBRES[base]}\ncompleta")
        x += 1
        for _, f in d.iterrows():
            ax.bar(x, f.promedio_sin_fase, yerr=f.desviacion_sin_fase, capsize=4,
                   color=colores[base], alpha=0.45, width=0.7)
            etiquetas.append(NOMBRES_FASE[f.fase_quitada])
            x += 1
        x += 0.6
    ax.set_xticks([p.get_x() + p.get_width() / 2 for p in ax.patches], etiquetas,
                  rotation=30, ha="right", fontsize=8)
    ax.set_ylabel("Aciertos (de 80)")
    ax.set_ylim(0, 80)
    ax.set_title("Ablaciones en modo BIRD: promedio de las rondas ± desviación estándar\n"
                 "(sin bigote: variante con una sola ronda por ahora)", fontsize=10)
    estilo(ax)
    fig.tight_layout()
    fig.savefig(os.path.join(DIR_GRAFICAS, "ablaciones_modo_bird.png"), dpi=150)
    plt.close(fig)


def costo_variante(nombre):
    """Costo medio, llamadas al LLM y mediana del tiempo por consulta de una configuración."""
    e = comun.leer_resultados(os.path.join(DIR, f"{nombre}_ejecuciones.csv"))
    if e.empty:
        return None
    costo = (e.tokens_entrada.fillna(0) * comun.PRECIO_ENTRADA
             + e.tokens_salida.fillna(0) * comun.PRECIO_SALIDA) / 1e6
    return {"costo_medio": costo.mean(), "llamadas": e.llamadas_llm.mean(),
            "segundos_mediana": e.segundos.median()}


def graficas_por_herramienta(df, modo="modo_bird"):
    """Una figura por herramienta con sus ablaciones: aciertos, aciertos por grupo y costo."""
    presentes = set(df.herramienta)
    for base, fases in ABLACIONES.items():
        variantes = [base] + [f"{base}_sin_{f}" for f in fases if f"{base}_sin_{f}" in presentes]
        if base not in presentes or len(variantes) == 1:
            continue
        nombres = ["completa"] + [NOMBRES_FASE[v.split("_sin_")[1]] for v in variantes[1:]]
        colores = plt.cm.tab10.colors
        fig, (a1, a2, a3) = plt.subplots(1, 3, figsize=(15, 4.5),
                                         gridspec_kw={"width_ratios": [1, 2.2, 1]})
        x = np.arange(len(variantes))
        totales = [df[df.herramienta == v].groupby("ronda")[modo].sum() for v in variantes]
        a1.bar(x, [t.mean() for t in totales], yerr=[t.std(ddof=1) for t in totales],
               capsize=4, color=[colores[i] for i in range(len(variantes))], width=0.65)
        a1.set_xticks(x, nombres, rotation=25, ha="right", fontsize=8)
        a1.set_ylim(0, 80)
        a1.set_ylabel("Aciertos (de 80)")
        a1.set_title("Aciertos (promedio ± DE)")
        ancho = 0.8 / len(variantes)
        for i, v in enumerate(variantes):
            g = df[df.herramienta == v].groupby(["grupo", "ronda"])[modo].sum().unstack("ronda")
            g = g.reindex(GRUPOS)
            a2.bar(np.arange(len(GRUPOS)) + (i - (len(variantes) - 1) / 2) * ancho,
                   g.mean(axis=1), ancho, yerr=g.std(axis=1, ddof=1), capsize=2,
                   color=colores[i], label=nombres[i])
        a2.set_xticks(np.arange(len(GRUPOS)), GRUPOS)
        a2.set_ylim(0, 10)
        a2.set_ylabel("Aciertos (de 10)")
        a2.set_title("Aciertos por grupo")
        a2.legend(fontsize=8, ncol=len(variantes), loc="upper center",
                  bbox_to_anchor=(0.5, -0.08), frameon=False)
        costos = [costo_variante(v) for v in variantes]
        a3.bar(x, [c["costo_medio"] * 1000 if c else 0 for c in costos],
               color=[colores[i] for i in range(len(variantes))], width=0.65)
        a3.set_xticks(x, nombres, rotation=25, ha="right", fontsize=8)
        a3.set_ylabel("Costo medio por consulta (USD × 1000)")
        a3.set_title("Costo")
        for ax in (a1, a2, a3):
            estilo(ax)
        r_base, r_var = int(totales[0].shape[0]), min(int(t.shape[0]) for t in totales[1:])
        rondas = (f"promedio de {r_base} rondas" if r_base == r_var else
                  f"completa: {r_base} rondas; variantes: {r_var} ronda{'s' if r_var > 1 else ''}")
        fig.suptitle(f"{NOMBRES[base]}: herramienta completa y sin cada fase (modo BIRD, {rondas})")
        fig.tight_layout()
        fig.savefig(os.path.join(DIR_GRAFICAS, f"ablaciones_{base}.png"), dpi=150)
        plt.close(fig)


def costo_y_tiempo():
    filas = []
    for herramienta in HERRAMIENTAS:
        ruta = os.path.join(DIR, f"{herramienta}_ejecuciones.csv")
        e = comun.leer_resultados(ruta)
        costo = (e.tokens_entrada.fillna(0) * comun.PRECIO_ENTRADA
                 + e.tokens_salida.fillna(0) * comun.PRECIO_SALIDA) / 1e6
        filas.append({"herramienta": herramienta, "costo_medio": costo.mean(),
                      "segundos_mediana": e.segundos.median()})
    return pd.DataFrame(filas)


def estilo(ax):
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(axis="y", color="#dddddd", linewidth=0.8)
    ax.set_axisbelow(True)


def graficas(rondas, grupos, ct):
    os.makedirs(DIR_GRAFICAS, exist_ok=True)
    r = rondas[rondas.modo == "modo_bird"].set_index("herramienta").loc[HERRAMIENTAS]
    n = int(r.rondas.iloc[0])

    fig, ax = plt.subplots(figsize=(7, 4))
    x = np.arange(len(HERRAMIENTAS))
    ax.bar(x, r.promedio, yerr=r.desviacion, capsize=5, color=COLOR, width=0.6)
    ax.set_xticks(x, [NOMBRES[h] for h in HERRAMIENTAS])
    ax.set_ylabel("Aciertos (de 80)")
    ax.set_ylim(0, 80)
    ax.set_title(f"Aciertos en modo BIRD: promedio de {n} rondas ± desviación estándar")
    estilo(ax)
    fig.tight_layout()
    fig.savefig(os.path.join(DIR_GRAFICAS, "aciertos_modo_bird.png"), dpi=150)
    plt.close(fig)

    g = grupos[grupos.modo == "modo_bird"]
    fig, ax = plt.subplots(figsize=(11, 4.5))
    ancho = 0.8 / len(HERRAMIENTAS)
    colores = plt.cm.tab10.colors
    for i, h in enumerate(HERRAMIENTAS):
        d = g[g.herramienta == h].set_index("grupo").loc[GRUPOS]
        ax.bar(np.arange(len(GRUPOS)) + (i - (len(HERRAMIENTAS) - 1) / 2) * ancho,
               d.promedio, ancho, yerr=d.desviacion, capsize=2, label=NOMBRES[h],
               color=colores[i])
    ax.set_xticks(np.arange(len(GRUPOS)), GRUPOS)
    ax.set_ylabel("Aciertos (de 10)")
    ax.set_ylim(0, 10)
    ax.set_title(f"Aciertos por grupo en modo BIRD: promedio de {n} rondas ± desviación estándar")
    ax.legend(ncol=6, fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.08), frameon=False)
    estilo(ax)
    fig.tight_layout()
    fig.savefig(os.path.join(DIR_GRAFICAS, "aciertos_por_grupo_modo_bird.png"), dpi=150)
    plt.close(fig)

    c = ct.set_index("herramienta").loc[HERRAMIENTAS]
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 4))
    a1.bar(x, c.costo_medio * 1000, color=COLOR, width=0.6)
    a1.set_ylabel("Costo medio por consulta (USD × 1000)")
    a1.set_title("Costo")
    a2.bar(x, c.segundos_mediana, color=COLOR, width=0.6)
    a2.set_ylabel("Mediana del tiempo por consulta (s)")
    a2.set_title("Tiempo")
    for ax in (a1, a2):
        ax.set_xticks(x, [NOMBRES[h] for h in HERRAMIENTAS], rotation=20)
        estilo(ax)
    fig.tight_layout()
    fig.savefig(os.path.join(DIR_GRAFICAS, "costo_y_tiempo.png"), dpi=150)
    plt.close(fig)


def main():
    df = pd.read_csv(os.path.join(DIR, "recalificacion.csv"))
    df["id"] = df["id"].astype(str)
    faltan = [h for h in HERRAMIENTAS if h not in set(df.herramienta)]
    if faltan:
        sys.exit(f"Faltan en recalificacion.csv: {faltan}. Corre antes recalificar.py.")

    rondas = por_ronda(df)
    grupos = por_grupo(df)
    pr = pruebas(df)
    ct = costo_y_tiempo()

    rondas.to_csv(os.path.join(DIR, "estadisticas_rondas.csv"), index=False)
    grupos.to_csv(os.path.join(DIR, "estadisticas_grupos.csv"), index=False)
    pr.to_csv(os.path.join(DIR, "estadisticas_pruebas.csv"), index=False)
    graficas(rondas, grupos, ct)
    ab = pd.concat([ablaciones(df, m) for m in MODOS], ignore_index=True)
    if len(ab):
        ab.to_csv(os.path.join(DIR, "estadisticas_ablaciones.csv"), index=False)
        grafica_ablaciones(ab[ab.modo == "modo_bird"])
        graficas_por_herramienta(df)

    r = rondas[rondas.modo == "modo_bird"].set_index("herramienta").loc[HERRAMIENTAS]
    columnas = [c for c in r.columns if c.startswith("ronda_")]
    print(f"Modo BIRD, {int(r.rondas.iloc[0])} rondas (de 80):")
    for h, f in r.iterrows():
        por = " ".join(f"{int(f[c]):>3}" for c in columnas)
        print(f"  {NOMBRES[h]:<15} {por}   promedio {f.promedio:5.2f} ± {f.desviacion:4.2f}")

    p = pr[pr.modo == "modo_bird"]
    print("\nPares con diferencia significativa (t pareada sobre las 80 consultas, Holm < 0.05):")
    sig = p[p.p_pareado_holm < 0.05]
    for _, f in sig.iterrows():
        print(f"  {NOMBRES[f.herramienta_a]} vs {NOMBRES[f.herramienta_b]}: "
              f"{f.diferencia_promedio:+.2f} aciertos, p = {f.p_pareado_holm:.4f}")
    if sig.empty:
        print("  ninguno")
    if len(ab):
        print("\nAblaciones (modo BIRD): promedio sin la fase frente a la herramienta completa")
        for _, f in ab[ab.modo == "modo_bird"].iterrows():
            print(f"  {NOMBRES[f.herramienta]:<8} {NOMBRES_FASE[f.fase_quitada]:<24} "
                  f"{f.promedio_sin_fase:5.2f} vs {f.promedio_completa:5.2f} "
                  f"({f.diferencia:+.2f}; pierde {f.consultas_que_pierde}, gana {f.consultas_que_gana}; "
                  f"p pareada Holm = {f.p_pareado_holm:.3f})")
    print(f"\nResultados en {DIR}/estadisticas_*.csv y gráficas en {DIR_GRAFICAS}/")


if __name__ == "__main__":
    main()
